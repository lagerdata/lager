# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.agent.policy

    The client side of the box's bench policy (``box/lager/policy.py``).

    The box decides. The CLI never fetches the policy before a command, so a
    box with no policy costs nothing extra. When the box refuses, it answers
    HTTP 403 with ``reason: policy_denied``. :class:`map_policy_refusals`
    turns that answer into exit code 11 (``policy_denied``), whichever command
    and whichever code path received it.

    A refusal by a net's safety limits (a ``reason`` starting with
    ``safety_``) exits 11 too: as a 403 through the same hook, or as the
    ``fault.reason`` of a command's 502 through :func:`die_if_refused`.

    It also holds the document rules ``lager policy validate`` checks, a copy
    of the box's (the CLI wheel does not ship ``box/``).
    ``test_policy_cli.py`` asserts the two agree.
"""

import datetime as _dt
import json

from .. import exit_codes

SCHEMA = 'lager.policy/1'
NAMESPACE = 'lager-policy'
MODES = ('supervised', 'envelope', 'autonomous')
ACTIONS = frozenset({
    'flash', 'erase', 'reset', 'halt', 'set', 'enable', 'disable', 'write',
    'cycle', 'send', 'move', 'any',
})
#: Box-level operations with no saved net, allowed by naming them under `nets`.
RESERVED_NAMES = ('dfu', 'ble', 'blufi', 'power-up')
MAX_LIFETIME = _dt.timedelta(days=7)
DEFAULT_LIFETIME = _dt.timedelta(hours=8)

FIX = ('Ask a human to change the bench policy (lager policy show, then lager policy set), '
       'or to run this themselves outside it.')
SAFETY_FIX = ("Ask a human whether the net's safety limits should change "
              '(lager nets show NET); do not change them yourself.')

#: The ``reason`` of a refusal by a net's safety limits (``box/lager/safety.py``).
SAFETY_REASON_PREFIX = 'safety_'


def is_refusal_reason(reason):
    """Is ``reason`` a refusal the bench made on purpose (exit 11)?"""
    return isinstance(reason, str) and (
        reason == 'policy_denied' or reason.startswith(SAFETY_REASON_PREFIX))


# --------------------------------------------------------------------------
# Refusals -> exit 11
# --------------------------------------------------------------------------

class _PolicyRefused(BaseException):
    """Carries a refusal out of whatever ``except Exception`` sits in between.

    A BaseException on purpose: many commands wrap their HTTP calls in a broad
    ``except Exception`` that would print a generic failure and exit 1. This
    passes through those to :class:`map_policy_refusals`, which turns it into
    the LagerError with exit code 11.
    """

    def __init__(self, body):
        super().__init__(body.get('error') or 'Refused by the bench policy.')
        self.body = body


def refusal_body(response):
    """The policy refusal in an HTTP response, or None."""
    if getattr(response, 'status_code', None) != 403:
        return None
    try:
        body = json.loads(response.content or b'{}')
    except (ValueError, TypeError):
        return None
    if isinstance(body, dict) and is_refusal_reason(body.get('reason')):
        return body
    return None


def fault_refusal_body(result):
    """The safety refusal in a failed command's reply body, or None.

    A box puts the refusal's reason in the reply's ``fault`` object
    (``box/lager/http_handlers/bench_fault.py``). A reply without one, from an
    older box, is not read as a refusal and keeps its old exit code.
    """
    fault = result.get('fault') if isinstance(result, dict) else None
    if not isinstance(fault, dict):
        return None
    reason = fault.get('reason')
    if not (isinstance(reason, str) and reason.startswith(SAFETY_REASON_PREFIX)):
        return None
    body = {'error': result.get('error'), 'reason': reason, 'rule': reason}
    if fault.get('net'):
        body['net'] = fault['net']
    return body


def die_if_refused(result):
    """End the command with exit 11 if ``result`` is a safety refusal.

    Prints and exits (``LagerError.die``) rather than raising, so a broad
    ``except Exception`` around the call site cannot turn it into exit 1.
    """
    body = fault_refusal_body(result)
    if body is not None:
        policy_denied_error(body).die()


def policy_denied_error(body):
    """The LagerError for a refusal body from the box."""
    from ..errors import LagerError
    reason = body.get('reason')
    if isinstance(reason, str) and reason.startswith(SAFETY_REASON_PREFIX):
        return _safety_refusal_error(body, LagerError)
    details = []
    if body.get('rule'):
        details.append(f"rule: {body['rule']}")
    if body.get('net'):
        details.append(f"net: {body['net']}")
    if body.get('action'):
        details.append(f"action: {body['action']}")
    if body.get('bound') is not None:
        details.append(f"allowed: {body['bound']}")
    if body.get('mode'):
        details.append(f"policy mode: {body['mode']}")
    return LagerError(
        body.get('error') or 'Refused by the bench policy.',
        cause=('The box\'s bench policy does not allow this'
               + (f" ({'; '.join(details)})" if details else '') + '.'),
        # One fix only, for the same reason as LAGER_READ_ONLY's: an agent
        # must not read a way around the policy as its next step.
        fixes=[FIX],
        exit_code=exit_codes.POLICY_DENIED,
    )


def _safety_refusal_error(body, LagerError):
    details = [f"rule: {body.get('rule') or body.get('reason')}"]
    if body.get('net'):
        details.append(f"net: {body['net']}")
    if body.get('limit_kind') and body.get('limit') is not None:
        details.append(f"{body['limit_kind']}: {body['limit']}")
    if body.get('requested') is not None:
        details.append(f"requested: {body['requested']}")
    return LagerError(
        body.get('error') or "Refused by the net's safety limits.",
        cause="The net's safety limits do not allow this (" + '; '.join(details) + ').',
        fixes=[SAFETY_FIX],
        exit_code=exit_codes.POLICY_DENIED,
    )


class map_policy_refusals:
    """While active, a box's ``policy_denied`` answer ends the command with exit 11.

    Wraps :meth:`requests.Session.send`, which every ``requests`` call goes
    through, in the same way :class:`cli.agent.read_only.enforce_read_only`
    wraps Click's invoke. Only a 403 is inspected, so normal responses (and
    streams) are untouched.
    """

    def __enter__(self):
        import requests
        self._saved = requests.Session.send
        real_send = self._saved

        def send(self_, request, **kwargs):  # type: ignore[no-redef]
            response = real_send(self_, request, **kwargs)
            body = refusal_body(response)
            if body is not None:
                raise _PolicyRefused(body)
            return response

        requests.Session.send = send  # type: ignore[assignment]
        return self

    def __exit__(self, exc_type, exc, tb):
        import requests
        requests.Session.send = self._saved
        if isinstance(exc, _PolicyRefused):
            raise policy_denied_error(exc.body) from None
        return False


# --------------------------------------------------------------------------
# The document (a copy of box/lager/policy.py's rules)
# --------------------------------------------------------------------------

class PolicyDocumentError(ValueError):
    """A policy document that the box would refuse."""


def parse_time(value, field_name):
    if not isinstance(value, str) or not value:
        raise PolicyDocumentError(f'{field_name} must be an ISO-8601 timestamp')
    text = value[:-1] + '+00:00' if value.endswith('Z') else value
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise PolicyDocumentError(f'{field_name} is not an ISO-8601 timestamp: {value!r}') from exc
    if parsed.tzinfo is None:
        raise PolicyDocumentError(f'{field_name} must carry a timezone (end it with Z)')
    return parsed.astimezone(_dt.timezone.utc)


def format_time(moment):
    return moment.astimezone(_dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def validate_document(doc):
    """Raise PolicyDocumentError for anything the box would refuse."""
    if not isinstance(doc, dict):
        raise PolicyDocumentError('the policy must be a JSON object')
    if doc.get('schema') != SCHEMA:
        raise PolicyDocumentError(f"schema must be {SCHEMA!r}, got {doc.get('schema')!r}")
    mode = doc.get('mode')
    if mode not in MODES:
        raise PolicyDocumentError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    serial = doc.get('serial', 0)
    if not isinstance(serial, int) or isinstance(serial, bool) or serial < 0:
        raise PolicyDocumentError('serial must be a non-negative integer')
    issued = parse_time(doc.get('issued_at'), 'issued_at')
    if doc.get('expires_at') is not None:
        expires = parse_time(doc.get('expires_at'), 'expires_at')
        if expires <= issued:
            raise PolicyDocumentError('expires_at must be after issued_at')
        if mode != 'supervised' and expires - issued > MAX_LIFETIME:
            raise PolicyDocumentError(f'an {mode} policy may last at most 7 days')
    elif mode != 'supervised':
        raise PolicyDocumentError(f'an {mode} policy must have expires_at')
    nets = doc.get('nets', {})
    if not isinstance(nets, dict):
        raise PolicyDocumentError('nets must map a net name to a list of actions')
    for name, actions in nets.items():
        if not isinstance(name, str) or not name:
            raise PolicyDocumentError('every key in nets must be a net name')
        if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
            raise PolicyDocumentError(f'nets.{name} must be a list of actions')
        unknown = sorted(set(actions) - ACTIONS)
        if unknown:
            raise PolicyDocumentError(
                f"nets.{name} names unknown actions: {', '.join(unknown)} "
                f"(known: {', '.join(sorted(ACTIONS))})")
    protected = doc.get('protected', [])
    if not isinstance(protected, list) or not all(isinstance(n, str) and n for n in protected):
        raise PolicyDocumentError('protected must be a list of net names')
    python = doc.get('python', {})
    if not isinstance(python, dict):
        raise PolicyDocumentError('python must be an object')
    if 'allowed' in python and not isinstance(python['allowed'], bool):
        raise PolicyDocumentError('python.allowed must be true or false')
    max_job = python.get('max_job_seconds')
    if max_job is not None and (not isinstance(max_job, (int, float)) or isinstance(max_job, bool)
                                or max_job <= 0):
        raise PolicyDocumentError('python.max_job_seconds must be a positive number')
    bindings = doc.get('net_bindings', {})
    if not isinstance(bindings, dict) or not all(isinstance(v, dict) for v in bindings.values()):
        raise PolicyDocumentError('net_bindings must map a net name to an object')
    for name, binding in bindings.items():
        limits = binding.get('safety_limits')
        if limits is not None and not isinstance(limits, dict):
            raise PolicyDocumentError(f'net_bindings.{name}.safety_limits must be an object')
    for text_field in ('source', 'issuer', 'box'):
        if doc.get(text_field) is not None and not isinstance(doc.get(text_field), str):
            raise PolicyDocumentError(f'{text_field} must be a string')
    return doc


def unknown_nets(doc, saved_names):
    """Names the document refers to that are neither saved nets nor reserved."""
    known = set(saved_names) | set(RESERVED_NAMES)
    named = set((doc.get('nets') or {})) | set(doc.get('protected') or [])
    return sorted(named - known)


_MEASUREMENT_ROLES = frozenset({
    'analog', 'logic', 'scope', 'scope-channel', 'thermocouple', 'watt-meter',
    'energy-analyzer', 'adc', 'dmm', 'webcam', 'audio', 'ble-sniffer', 'rotation',
})


def build_bindings(saved_nets):
    """``net_bindings`` from ``GET /nets/list``: every saved net, not only the
    ones the policy names.

    Every net is bound so that a net added or relabelled in the saved-nets
    file after signing cannot claim an instrument the policy signed for
    another net. When one name has several records (a supply and a battery on
    one instrument), the binding keeps the first role the policy gates.
    """
    bindings = {}
    for record in saved_nets or []:
        if not isinstance(record, dict):
            continue
        name = record.get('name')
        if not isinstance(name, str) or not name:
            continue
        role = record.get('role')
        entry = bindings.get(name)
        if entry is None:
            entry = {'role': role}
            for key in ('instrument', 'address'):
                if record.get(key) is not None:
                    entry[key] = record.get(key)
            channel = record.get('channel', record.get('pin'))
            if channel is not None:
                entry['channel'] = channel
            limits = record.get('safety_limits')
            if isinstance(limits, dict) and limits:
                entry['safety_limits'] = dict(limits)
            bindings[name] = entry
        elif entry.get('role') in _MEASUREMENT_ROLES and role not in _MEASUREMENT_ROLES:
            entry['role'] = role
    return bindings


def canonical_bytes(doc):
    """The exact bytes that are signed and installed."""
    return (json.dumps(doc, indent=2, sort_keys=True) + '\n').encode('utf-8')
