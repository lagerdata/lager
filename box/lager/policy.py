# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Bench policy: what may change on this bench without a human approving each step.

Three modes:

* ``supervised`` -- today's behavior, and what a box with no policy runs. The
  box enforces only per-net ``safety_limits`` and, when a policy names them,
  protected nets. An agent asks a human before each action that changes the
  bench.
* ``envelope`` -- the box allows the actions the policy lists, per net, and
  refuses the rest. An agent acts inside that envelope without asking.
* ``autonomous`` -- every action is allowed, except on protected nets.
  ``safety_limits`` still apply.

The policy binds every caller. The box cannot tell a human's request from an
agent's, so a human who needs more re-signs the policy.

**Where it lives, and why it can be trusted.** The policy is a JSON document
signed with ``ssh-keygen -Y sign`` (namespace ``lager-policy``) by a key whose
public half is listed in ``allowed_signers``. All three files live in a
directory the box host owns and mounts read-only into the container
(``/etc/lager-policy``), so nothing running in the container -- a test script
included -- can edit, replace or delete them. The signature is what makes a
copied or hand-edited document worthless. ``lager policy set`` writes the
directory over SSH.

States:

* no ``allowed_signers`` -- the policy system is off. Identical to a box that
  predates it.
* signers and a valid document -- the document's mode, or ``supervised`` once
  it is past ``expires_at``. Protected nets and the signed limits stay on.
* signers but a missing, unsigned, badly signed or malformed document -- fail
  closed. Every action is refused except turning an output off.

Per-net bounds stay in the net's ``safety_limits``. ``lager policy set`` copies
them into the signed document (``net_bindings``), and the box enforces the
stricter of the saved and the signed values, so editing the saved-nets file
cannot raise a ceiling while a policy is in force.

The document has ``source`` and ``issuer`` fields so that a control plane can
issue policies later with its own key.
"""
from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import json
import logging
import os
import struct
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: What ``error`` says when the policy files cannot be read or parsed. The
#: exception itself goes to the box log, never into a reply: it can carry
#: file paths and parser internals.
UNREADABLE_ERROR = 'policy could not be read; see the box log'
NOT_JSON_ERROR = 'policy.json is not valid JSON; see the box log'

POLICY_DIR_ENV = 'LAGER_POLICY_DIR'
DEFAULT_POLICY_DIR = '/etc/lager-policy'
SIGNERS_FILE = 'allowed_signers'
DOCUMENT_FILE = 'policy.json'
SIGNATURE_FILE = 'policy.json.sig'

NAMESPACE = 'lager-policy'
SCHEMA = 'lager.policy/1'

SUPERVISED = 'supervised'
ENVELOPE = 'envelope'
AUTONOMOUS = 'autonomous'
MODES = (SUPERVISED, ENVELOPE, AUTONOMOUS)

STATE_NONE = 'none'
STATE_ACTIVE = 'active'
STATE_EXPIRED = 'expired'
STATE_INVALID = 'invalid'

#: Every action a policy can name. ``any`` allows all of them on one net.
ACTIONS = frozenset({
    'flash', 'erase', 'reset', 'halt',   # debug (and `send` for RTT writes)
    'set', 'enable', 'disable',          # supply, battery, eload, solar
    'write',                             # gpo, dac, i2c, spi, ble
    'cycle',                             # usb
    'send',                              # uart
    'move',                              # arm, actuate
    'any',
})

#: Actions that only ever move a net towards its safe state. Allowed in every
#: mode, even when the policy is invalid -- except on a protected net, which is
#: never touched.
OFF_ACTIONS = frozenset({'disable'})

#: Roles that only measure. Configuring one (a scope's timebase, a meter's
#: range) changes nothing on the DUT, so the policy does not gate them. Any
#: other role -- including one this list does not know -- is gated.
MEASUREMENT_ROLES = frozenset({
    'analog', 'logic', 'scope', 'scope-channel', 'thermocouple', 'watt-meter',
    'energy-analyzer', 'adc', 'dmm', 'webcam', 'audio', 'ble-sniffer', 'rotation',
})


def role_is_gated(role: Optional[str]) -> bool:
    """False for a measurement-only role; True for every other, unknown included."""
    return not (isinstance(role, str) and role in MEASUREMENT_ROLES)


#: The longest an envelope or autonomous policy may run before a human renews it.
MAX_LIFETIME = _dt.timedelta(days=7)

RULE_NOT_IN_ENVELOPE = 'not_in_envelope'
RULE_PROTECTED_NET = 'protected_net'
RULE_PYTHON_NOT_ALLOWED = 'python_not_allowed'
RULE_JOB_TOO_LONG = 'job_too_long'
RULE_POLICY_INVALID = 'policy_invalid'
RULE_BINDING_MISMATCH = 'binding_mismatch'
RULE_NET_UNIDENTIFIED = 'net_unidentified'


class PolicyError(ValueError):
    """A policy document or its signature is not acceptable."""


class PolicyDenied(Exception):
    """The bench policy refused an action.

    ``reason`` is always ``policy_denied``. That string is what the CLI keys
    exit code 11 on, so it is part of the wire contract.
    """

    reason = 'policy_denied'
    #: The ``lager`` CLI's exit code for this refusal (``policy_denied``).
    exit_code = 11

    def __init__(self, rule: str, message: str, *, net: Optional[str] = None,
                 action: Optional[str] = None, mode: Optional[str] = None,
                 policy_hash: Optional[str] = None, bound: Any = None,
                 requested: Any = None) -> None:
        self.rule = rule
        self.net = net
        self.action = action
        self.mode = mode
        self.policy_hash = policy_hash
        self.bound = bound
        self.requested = requested
        super().__init__(message)

    @classmethod
    def from_dict(cls, body: Dict[str, Any]) -> 'PolicyDenied':
        """Rebuild a refusal from the HTTP body another box service sent."""
        return cls(str(body.get('rule') or 'policy_denied'),
                   str(body.get('error') or 'Refused by the bench policy.'),
                   net=body.get('net'), action=body.get('action'), mode=body.get('mode'),
                   policy_hash=body.get('policy_hash'), bound=body.get('bound'),
                   requested=body.get('requested'))

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body (status 403)."""
        body: Dict[str, Any] = {
            'error': str(self),
            'reason': self.reason,
            'rule': self.rule,
            'net': self.net,
            'action': self.action,
            'mode': self.mode,
            'policy_hash': self.policy_hash,
        }
        if self.bound is not None:
            body['bound'] = self.bound
        if self.requested is not None:
            body['requested'] = self.requested
        return body


# --------------------------------------------------------------------------
# ssh-keygen signatures (SSHSIG), verified without shelling out.
# --------------------------------------------------------------------------

_SSHSIG_MAGIC = b'SSHSIG'
_ARMOR_BEGIN = '-----BEGIN SSH SIGNATURE-----'
_ARMOR_END = '-----END SSH SIGNATURE-----'
_SUPPORTED_KEY_TYPES = ('ssh-ed25519',)


def _read_string(buf: bytes, offset: int) -> Tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise PolicyError('signature is truncated')
    (length,) = struct.unpack('>I', buf[offset:offset + 4])
    start = offset + 4
    end = start + length
    if end > len(buf):
        raise PolicyError('signature is truncated')
    return buf[start:end], end


def _ssh_string(data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + data


def key_fingerprint(key_blob: bytes) -> str:
    """``SHA256:...``, the form ``ssh-keygen -l`` prints."""
    digest = hashlib.sha256(key_blob).digest()
    return 'SHA256:' + base64.b64encode(digest).decode('ascii').rstrip('=')


def parse_allowed_signers(text: str) -> List[bytes]:
    """Public-key blobs from an ``allowed_signers`` file that may sign policies.

    Format, one per line: ``principals [options] keytype base64key [comment]``.
    A line whose ``namespaces="..."`` option leaves out ``lager-policy`` is
    skipped. Only ed25519 keys are accepted.
    """
    keys: List[bytes] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        tokens = line.split()
        for index, token in enumerate(tokens):
            if token in _SUPPORTED_KEY_TYPES and index + 1 < len(tokens):
                options = ' '.join(tokens[1:index])
                if 'namespaces=' in options:
                    allowed = options.split('namespaces=', 1)[1].split(' ', 1)[0].strip('"')
                    if NAMESPACE not in allowed.split(','):
                        break
                try:
                    blob = base64.b64decode(tokens[index + 1], validate=True)
                except (ValueError, binascii.Error):
                    break
                keys.append(blob)
                break
    return keys


def verify_signature(message: bytes, armored: str, allowed: Iterable[bytes]) -> bytes:
    """Check an ``ssh-keygen -Y sign`` signature over ``message``.

    Returns the signing key's blob. Raises :class:`PolicyError` when the
    signature is malformed, from a key not in ``allowed``, for a different
    namespace, or does not verify.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    text = armored.strip()
    if not text.startswith(_ARMOR_BEGIN) or not text.endswith(_ARMOR_END):
        raise PolicyError('signature file is not an SSH signature')
    body = ''.join(text[len(_ARMOR_BEGIN):-len(_ARMOR_END)].split())
    try:
        blob = base64.b64decode(body, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise PolicyError('signature file is not valid base64') from exc

    if blob[:6] != _SSHSIG_MAGIC:
        raise PolicyError('signature file is not an SSH signature')
    offset = 6
    if offset + 4 > len(blob):
        raise PolicyError('signature is truncated')
    (version,) = struct.unpack('>I', blob[offset:offset + 4])
    offset += 4
    if version != 1:
        raise PolicyError(f'unsupported signature version {version}')
    public_key, offset = _read_string(blob, offset)
    namespace, offset = _read_string(blob, offset)
    reserved, offset = _read_string(blob, offset)
    hash_alg, offset = _read_string(blob, offset)
    signature, offset = _read_string(blob, offset)

    if namespace != NAMESPACE.encode():
        raise PolicyError(f"signature is for namespace {namespace.decode(errors='replace')!r}, "
                          f"not {NAMESPACE!r}")
    allowed_keys = list(allowed)
    if public_key not in allowed_keys:
        raise PolicyError(f'signed by {key_fingerprint(public_key)}, which is not in '
                          f'{SIGNERS_FILE}')

    key_type, key_offset = _read_string(public_key, 0)
    if key_type.decode(errors='replace') not in _SUPPORTED_KEY_TYPES:
        raise PolicyError(f"unsupported key type {key_type.decode(errors='replace')!r}")
    raw_key, _ = _read_string(public_key, key_offset)

    sig_type, sig_offset = _read_string(signature, 0)
    if sig_type != key_type:
        raise PolicyError('signature type does not match the key')
    raw_sig, _ = _read_string(signature, sig_offset)

    if hash_alg == b'sha512':
        digest = hashlib.sha512(message).digest()
    elif hash_alg == b'sha256':
        digest = hashlib.sha256(message).digest()
    else:
        raise PolicyError(f"unsupported hash {hash_alg.decode(errors='replace')!r}")

    signed = (_SSHSIG_MAGIC + _ssh_string(namespace) + _ssh_string(reserved)
              + _ssh_string(hash_alg) + _ssh_string(digest))
    try:
        Ed25519PublicKey.from_public_bytes(raw_key).verify(raw_sig, signed)
    except (InvalidSignature, ValueError) as exc:
        raise PolicyError('signature does not verify') from exc
    return public_key


# --------------------------------------------------------------------------
# The document.
# --------------------------------------------------------------------------

def parse_time(value: Any, field_name: str) -> _dt.datetime:
    """An ISO-8601 timestamp with a timezone, as an aware UTC datetime."""
    if not isinstance(value, str) or not value:
        raise PolicyError(f'{field_name} must be an ISO-8601 timestamp')
    text = value[:-1] + '+00:00' if value.endswith('Z') else value
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise PolicyError(f'{field_name} is not an ISO-8601 timestamp: {value!r}') from exc
    if parsed.tzinfo is None:
        raise PolicyError(f'{field_name} must carry a timezone (end it with Z)')
    return parsed.astimezone(_dt.timezone.utc)


def validate_document(doc: Any) -> Dict[str, Any]:
    """Check a policy document's shape. Returns it unchanged, or raises.

    Shared with the CLI's ``lager policy validate`` through a copy of the
    rules, so keep the error wording plain: it is shown to the human.
    """
    if not isinstance(doc, dict):
        raise PolicyError('the policy must be a JSON object')
    if doc.get('schema') != SCHEMA:
        raise PolicyError(f"schema must be {SCHEMA!r}, got {doc.get('schema')!r}")
    mode = doc.get('mode')
    if mode not in MODES:
        raise PolicyError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")

    serial = doc.get('serial', 0)
    if not isinstance(serial, int) or isinstance(serial, bool) or serial < 0:
        raise PolicyError('serial must be a non-negative integer')

    issued = parse_time(doc.get('issued_at'), 'issued_at')
    if doc.get('expires_at') is not None:
        expires = parse_time(doc.get('expires_at'), 'expires_at')
        if expires <= issued:
            raise PolicyError('expires_at must be after issued_at')
        if mode != SUPERVISED and expires - issued > MAX_LIFETIME:
            raise PolicyError(f'an {mode} policy may last at most 7 days')
    elif mode != SUPERVISED:
        raise PolicyError(f'an {mode} policy must have expires_at')

    nets = doc.get('nets', {})
    if not isinstance(nets, dict):
        raise PolicyError('nets must map a net name to a list of actions')
    for name, actions in nets.items():
        if not isinstance(name, str) or not name:
            raise PolicyError('every key in nets must be a net name')
        if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
            raise PolicyError(f'nets.{name} must be a list of actions')
        unknown = sorted(set(actions) - ACTIONS)
        if unknown:
            raise PolicyError(f"nets.{name} names unknown actions: {', '.join(unknown)} "
                              f"(known: {', '.join(sorted(ACTIONS))})")

    protected = doc.get('protected', [])
    if not isinstance(protected, list) or not all(isinstance(n, str) and n for n in protected):
        raise PolicyError('protected must be a list of net names')

    python = doc.get('python', {})
    if not isinstance(python, dict):
        raise PolicyError('python must be an object')
    if 'allowed' in python and not isinstance(python['allowed'], bool):
        raise PolicyError('python.allowed must be true or false')
    max_job = python.get('max_job_seconds')
    if max_job is not None and (not isinstance(max_job, (int, float)) or isinstance(max_job, bool)
                                or max_job <= 0):
        raise PolicyError('python.max_job_seconds must be a positive number')

    bindings = doc.get('net_bindings', {})
    if not isinstance(bindings, dict) or not all(isinstance(v, dict) for v in bindings.values()):
        raise PolicyError('net_bindings must map a net name to an object')
    for name, binding in bindings.items():
        limits = binding.get('safety_limits')
        if limits is not None and not isinstance(limits, dict):
            raise PolicyError(f'net_bindings.{name}.safety_limits must be an object')

    for text_field in ('source', 'issuer', 'box'):
        if doc.get(text_field) is not None and not isinstance(doc.get(text_field), str):
            raise PolicyError(f'{text_field} must be a string')
    return doc


@dataclass
class EffectivePolicy:
    """The policy the box is enforcing right now."""

    state: str = STATE_NONE
    mode: str = SUPERVISED
    document: Optional[Dict[str, Any]] = None
    policy_hash: Optional[str] = None
    issuer: Optional[str] = None
    error: Optional[str] = None
    protected: frozenset = field(default_factory=frozenset)
    nets: Dict[str, List[str]] = field(default_factory=dict)
    bindings: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    python: Dict[str, Any] = field(default_factory=dict)

    def summary(self) -> Dict[str, Any]:
        """What ``GET /status`` and ``lager hello --json`` report."""
        doc = self.document or {}
        return {
            'state': self.state,
            'mode': self.mode,
            'hash': self.policy_hash,
            'serial': doc.get('serial'),
            'issued_at': doc.get('issued_at'),
            'expires_at': doc.get('expires_at'),
            'source': doc.get('source'),
            'issuer': self.issuer,
            'error': self.error,
        }


def policy_dir() -> str:
    return os.environ.get(POLICY_DIR_ENV) or DEFAULT_POLICY_DIR


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def evaluate(signers_text: Optional[str], document_bytes: Optional[bytes],
             signature_text: Optional[str], now: Optional[_dt.datetime] = None) -> EffectivePolicy:
    """Decide the effective policy from the three files' contents.

    ``signers_text`` None means the file does not exist: the system is off.
    Pure, so the unit tests drive it without a filesystem.
    """
    if signers_text is None:
        return EffectivePolicy()

    def invalid(message: str, policy_hash: Optional[str] = None) -> EffectivePolicy:
        return EffectivePolicy(state=STATE_INVALID, mode=SUPERVISED,
                               policy_hash=policy_hash, error=message)

    keys = parse_allowed_signers(signers_text)
    if not keys:
        return invalid(f'{SIGNERS_FILE} lists no ed25519 key for {NAMESPACE}')
    if document_bytes is None:
        return invalid(f'{DOCUMENT_FILE} is missing')
    policy_hash = 'sha256:' + hashlib.sha256(document_bytes).hexdigest()
    if signature_text is None:
        return invalid(f'{SIGNATURE_FILE} is missing', policy_hash)
    try:
        signer = verify_signature(document_bytes, signature_text, keys)
        doc = json.loads(document_bytes.decode('utf-8'))
        validate_document(doc)
    except PolicyError as exc:
        return invalid(str(exc), policy_hash)
    except (ValueError, UnicodeDecodeError):
        logger.warning('bench policy: %s is not valid JSON', DOCUMENT_FILE, exc_info=True)
        return invalid(NOT_JSON_ERROR, policy_hash)

    now = now or _utcnow()
    state = STATE_ACTIVE
    mode = doc['mode']
    if doc.get('expires_at') is not None and now >= parse_time(doc['expires_at'], 'expires_at'):
        state = STATE_EXPIRED
        mode = SUPERVISED

    return EffectivePolicy(
        state=state,
        mode=mode,
        document=doc,
        policy_hash=policy_hash,
        issuer=key_fingerprint(signer),
        protected=frozenset(doc.get('protected') or ()),
        nets={k: list(v) for k, v in (doc.get('nets') or {}).items()},
        bindings=dict(doc.get('net_bindings') or {}),
        python=dict(doc.get('python') or {}),
    )


# --------------------------------------------------------------------------
# Loading, cached on the files' identity.
# --------------------------------------------------------------------------

_cache_lock = threading.Lock()
_cache_key: Optional[tuple] = None
_cache_value: Optional[EffectivePolicy] = None
_cache_checked_at: Optional[_dt.datetime] = None


def _identity(path: str) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return ('unreadable',)
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _read(path: str, binary: bool = False):
    try:
        with open(path, 'rb' if binary else 'r') as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def load(now: Optional[_dt.datetime] = None) -> EffectivePolicy:
    """The effective policy. Re-reads the files only when one of them changes.

    Expiry is time-based, so a cached result is re-evaluated at least once a
    minute even when nothing on disk changed.
    """
    global _cache_key, _cache_value, _cache_checked_at
    base = policy_dir()
    paths = [os.path.join(base, name) for name in (SIGNERS_FILE, DOCUMENT_FILE, SIGNATURE_FILE)]
    key = (base,) + tuple(_identity(p) for p in paths)
    current = now or _utcnow()
    with _cache_lock:
        fresh = (_cache_checked_at is not None
                 and abs((current - _cache_checked_at).total_seconds()) < 60)
        if key == _cache_key and _cache_value is not None and fresh and now is None:
            return _cache_value
        try:
            signers = _read(paths[0])
            document = _read(paths[1], binary=True)
            signature = _read(paths[2])
        except OSError:
            # The directory exists but cannot be read: refuse, do not open up.
            logger.warning('bench policy: cannot read %s', base, exc_info=True)
            value = EffectivePolicy(state=STATE_INVALID, error=UNREADABLE_ERROR)
        else:
            value = evaluate(signers, document, signature, now=current)
        _cache_key, _cache_value, _cache_checked_at = key, value, current
        return value


def reset_cache() -> None:
    """Forget the cached policy. For tests."""
    global _cache_key, _cache_value, _cache_checked_at
    with _cache_lock:
        _cache_key = _cache_value = _cache_checked_at = None


def summary() -> Dict[str, Any]:
    """The policy block for ``GET /status``."""
    return load().summary()


def public_view() -> Dict[str, Any]:
    """``GET /policy``: the summary plus the signed document itself."""
    effective = load()
    body: Dict[str, Any] = dict(effective.summary())
    body['document'] = effective.document
    return body


# --------------------------------------------------------------------------
# Decisions.
# --------------------------------------------------------------------------

def _deny(effective: EffectivePolicy, rule: str, message: str, **extra) -> PolicyDenied:
    return PolicyDenied(rule, message, mode=effective.mode,
                        policy_hash=effective.policy_hash, **extra)


def check(net: Optional[str], action: str, *, effective: Optional[EffectivePolicy] = None) -> None:
    """Refuse ``action`` on ``net`` unless the bench policy allows it.

    Reads are never passed here. ``net`` is None when the caller could not
    say which saved net it targets.

    Raises:
        PolicyDenied: with the rule that refused it.
    """
    pol = effective or load()
    if pol.state == STATE_NONE:
        return
    if pol.state == STATE_INVALID:
        if action in OFF_ACTIONS:
            return
        raise _deny(pol, RULE_POLICY_INVALID,
                    f"Refused {action} on net '{net}': the bench policy on this box is invalid "
                    f"({pol.error}), so only turning outputs off is allowed.",
                    net=net, action=action)
    if net and net in pol.protected:
        raise _deny(pol, RULE_PROTECTED_NET,
                    f"Refused {action} on net '{net}': the bench policy protects this net.",
                    net=net, action=action)
    if action in OFF_ACTIONS:
        return
    if pol.mode == SUPERVISED:
        return
    if not net:
        raise _deny(pol, RULE_NET_UNIDENTIFIED,
                    f'Refused {action}: the target net could not be identified, and the bench '
                    f'policy is in {pol.mode} mode. Address the instrument through a saved net.',
                    action=action)
    if pol.mode == AUTONOMOUS:
        return
    allowed = pol.nets.get(net, [])
    if action in allowed or 'any' in allowed:
        return
    raise _deny(pol, RULE_NOT_IN_ENVELOPE,
                f"Refused {action} on net '{net}': the bench policy allows "
                f"{', '.join(allowed) if allowed else 'nothing'} on this net.",
                net=net, action=action, bound=allowed)


def check_python(timeout_s: Optional[float], *, effective: Optional[EffectivePolicy] = None) -> None:
    """Refuse a ``lager python`` job the policy does not allow.

    In envelope mode a job needs ``python.allowed``. When ``max_job_seconds``
    is set, the job must ask for a timeout no longer than it.
    """
    pol = effective or load()
    if pol.state == STATE_NONE:
        return
    if pol.state == STATE_INVALID:
        raise _deny(pol, RULE_POLICY_INVALID,
                    f'Refused lager python: the bench policy on this box is invalid ({pol.error}).',
                    action='python')
    if pol.mode == SUPERVISED:
        return
    allowed = pol.python.get('allowed')
    if allowed is False or (pol.mode == ENVELOPE and not allowed):
        raise _deny(pol, RULE_PYTHON_NOT_ALLOWED,
                    f'Refused lager python: the bench policy ({pol.mode} mode) does not allow '
                    f'scripts.', action='python')
    max_job = pol.python.get('max_job_seconds')
    if max_job is None:
        return
    if timeout_s is None or timeout_s <= 0 or timeout_s > max_job:
        shown = 'no timeout' if not timeout_s or timeout_s <= 0 else f'--timeout {timeout_s:g}'
        raise _deny(pol, RULE_JOB_TOO_LONG,
                    f'Refused lager python with {shown}: the bench policy allows jobs of at most '
                    f'{max_job:g} s. Pass --timeout {max_job:g} or less.',
                    action='python', bound=max_job, requested=timeout_s)


def binding_for(net: Optional[str], *, effective: Optional[EffectivePolicy] = None
                ) -> Optional[Dict[str, Any]]:
    """The signed binding for ``net`` (address, channel, limits), if any."""
    if not net:
        return None
    pol = effective or load()
    if pol.state not in (STATE_ACTIVE, STATE_EXPIRED):
        return None
    binding = pol.bindings.get(net)
    return binding if isinstance(binding, dict) else None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def effective_limits(net: Optional[str], saved: Optional[Dict[str, Any]],
                     *, effective: Optional[EffectivePolicy] = None) -> Optional[Dict[str, Any]]:
    """The stricter of a net's saved ``safety_limits`` and the signed snapshot.

    A ceiling present in only one of the two applies as is. ``allow_destructive``
    is False when either says so.
    """
    binding = binding_for(net, effective=effective)
    signed = binding.get('safety_limits') if binding else None
    if not isinstance(signed, dict) or not signed:
        return saved
    merged: Dict[str, Any] = dict(saved or {})
    for key, value in signed.items():
        if key == 'allow_destructive':
            if value is False:
                merged[key] = False
            continue
        if _number(value):
            current = merged.get(key)
            merged[key] = min(float(current), float(value)) if _number(current) else value  # type: ignore[arg-type]
        else:
            merged.setdefault(key, value)
    return merged or None
