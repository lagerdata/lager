# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The bench policy (box/lager/policy.py): signatures, states and decisions.

Signatures are made with the real ``ssh-keygen -Y sign``, the same tool
``lager policy set`` uses, so a change in either the SSHSIG parsing or the
signing invocation shows up here. The tests skip when ssh-keygen is absent.

What is load-bearing:

* A policy directory with signers but no valid document FAILS CLOSED: every
  action except turning an output off is refused. Deleting or corrupting the
  document must never open the bench up.
* A document edited after signing, or signed by a key that is not pinned, is
  invalid, not ignored.
* Protected nets are refused in every mode, even for ``disable``.
"""

import datetime as dt
import json
import os
import shutil
import subprocess

import pytest

from lager import policy

pytestmark = pytest.mark.skipif(shutil.which('ssh-keygen') is None,
                                reason='needs ssh-keygen')

NOW = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.timezone.utc)


def _iso(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


def _doc(**overrides):
    doc = {
        'schema': 'lager.policy/1',
        'mode': 'envelope',
        'serial': 3,
        'issued_at': _iso(NOW - dt.timedelta(hours=1)),
        'expires_at': _iso(NOW + dt.timedelta(hours=7)),
        'source': 'local',
        'nets': {'SWD': ['flash', 'reset'], 'VDD': ['set', 'enable'], 'GPIO1': ['any']},
        'protected': ['HUB3'],
        'python': {'allowed': True, 'max_job_seconds': 600},
        'net_bindings': {
            'VDD': {'role': 'power-supply', 'address': 'USB0::A::INSTR', 'channel': 1,
                    'safety_limits': {'max_voltage': 3.6}},
        },
    }
    doc.update(overrides)
    return doc


@pytest.fixture(scope='module')
def keys(tmp_path_factory):
    base = tmp_path_factory.mktemp('keys')
    out = {}
    for name in ('good', 'other'):
        path = base / name
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', name,
                        '-f', str(path)], check=True)
        out[name] = path
    return out


def _signer_line(key_path, namespaces='lager-policy'):
    key_type, blob = (key_path.with_suffix('.pub')).read_text().split()[:2]
    return f'someone namespaces="{namespaces}" {key_type} {blob}\n'


def _sign(key_path, path, namespace='lager-policy'):
    sig = path.parent / (path.name + '.sig')
    if sig.exists():
        sig.unlink()
    subprocess.run(['ssh-keygen', '-q', '-Y', 'sign', '-f', str(key_path), '-n', namespace,
                    str(path)], check=True)


@pytest.fixture
def policy_dir(tmp_path, monkeypatch, keys):
    """Write a policy directory and point the box at it. Returns a writer."""
    monkeypatch.setenv(policy.POLICY_DIR_ENV, str(tmp_path))
    policy.reset_cache()

    def write(doc=None, *, signer='good', pinned=('good',), namespace='lager-policy',
              edit_after_signing=False, signers=True, document=True, signature=True):
        for name in ('allowed_signers', 'policy.json', 'policy.json.sig'):
            if (tmp_path / name).exists():
                (tmp_path / name).unlink()
        if signers:
            (tmp_path / 'allowed_signers').write_text(
                ''.join(_signer_line(keys[k]) for k in pinned))
        if doc is not None and document:
            path = tmp_path / 'policy.json'
            path.write_text(json.dumps(doc, indent=2))
            _sign(keys[signer], path, namespace)
            if edit_after_signing:
                tampered = dict(doc, mode='autonomous')
                path.write_text(json.dumps(tampered, indent=2))
            if not signature:
                (tmp_path / 'policy.json.sig').unlink()
        policy.reset_cache()
        return policy.load(now=NOW)

    yield write
    policy.reset_cache()


def _denied(effective, net, action):
    with pytest.raises(policy.PolicyDenied) as caught:
        policy.check(net, action, effective=effective)
    return caught.value


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

def test_no_signers_is_no_policy(policy_dir):
    effective = policy_dir(signers=False)
    assert effective.state == policy.STATE_NONE
    assert effective.mode == policy.SUPERVISED
    policy.check('anything', 'flash', effective=effective)
    policy.check(None, 'set', effective=effective)
    policy.check_python(None, effective=effective)


def test_missing_directory_is_no_policy(tmp_path, monkeypatch):
    monkeypatch.setenv(policy.POLICY_DIR_ENV, str(tmp_path / 'absent'))
    policy.reset_cache()
    assert policy.load().state == policy.STATE_NONE
    policy.reset_cache()


def test_a_valid_signed_document_is_active(policy_dir, keys):
    effective = policy_dir(_doc())
    assert effective.state == policy.STATE_ACTIVE, effective.error
    assert effective.mode == policy.ENVELOPE
    assert effective.policy_hash.startswith('sha256:')
    fingerprint = subprocess.run(
        ['ssh-keygen', '-l', '-E', 'sha256', '-f', str(keys['good']) + '.pub'],
        capture_output=True, text=True, check=True).stdout.split()[1]
    assert effective.issuer == fingerprint


@pytest.mark.parametrize('case, kwargs', [
    ('edited after signing', {'edit_after_signing': True}),
    ('signed by a key that is not pinned', {'signer': 'other'}),
    ('signed for another namespace', {'namespace': 'file'}),
    ('signature missing', {'signature': False}),
    ('document missing', {'document': False}),
])
def test_invalid_states_fail_closed(policy_dir, case, kwargs):
    effective = policy_dir(_doc(), **kwargs)
    assert effective.state == policy.STATE_INVALID, case
    refused = _denied(effective, 'VDD', 'set')
    assert refused.rule == policy.RULE_POLICY_INVALID
    # Even an action the document would allow.
    assert _denied(effective, 'SWD', 'flash').rule == policy.RULE_POLICY_INVALID
    # Turning an output off is the safe direction, and stays allowed.
    policy.check('VDD', 'disable', effective=effective)
    with pytest.raises(policy.PolicyDenied):
        policy.check_python(60, effective=effective)


def test_signers_with_no_usable_key_fail_closed(policy_dir, tmp_path):
    policy_dir(_doc())
    (tmp_path / 'allowed_signers').write_text('# nothing here\n')
    policy.reset_cache()
    assert policy.load(now=NOW).state == policy.STATE_INVALID


def test_a_signer_scoped_to_another_namespace_is_not_accepted(policy_dir, tmp_path, keys):
    policy_dir(_doc())
    (tmp_path / 'allowed_signers').write_text(_signer_line(keys['good'], namespaces='git'))
    policy.reset_cache()
    assert policy.load(now=NOW).state == policy.STATE_INVALID


@pytest.mark.parametrize('bad', [
    {'schema': 'lager.policy/2'},
    {'mode': 'yolo'},
    {'expires_at': None},
    {'expires_at': _iso(NOW + dt.timedelta(days=8))},
    {'nets': {'VDD': ['explode']}},
    {'python': {'allowed': 'yes'}},
    {'protected': 'HUB3'},
    {'issued_at': '2026-12-17T00:00:00'},
])
def test_a_malformed_document_is_invalid(policy_dir, bad):
    effective = policy_dir(_doc(**bad))
    assert effective.state == policy.STATE_INVALID, bad


def test_expiry_falls_back_to_supervised_and_keeps_protection(policy_dir):
    doc = _doc(issued_at=_iso(NOW - dt.timedelta(hours=9)),
               expires_at=_iso(NOW - dt.timedelta(hours=1)))
    effective = policy_dir(doc)
    assert effective.state == policy.STATE_EXPIRED
    assert effective.mode == policy.SUPERVISED
    policy.check('VDD', 'set', effective=effective)            # back to supervised
    policy.check('NOT_LISTED', 'flash', effective=effective)
    assert _denied(effective, 'HUB3', 'enable').rule == policy.RULE_PROTECTED_NET
    # The signed limits still apply after expiry.
    assert policy.effective_limits('VDD', {'max_voltage': 5.0}, effective=effective) == \
        {'max_voltage': 3.6}


def test_a_supervised_policy_needs_no_expiry(policy_dir):
    doc = _doc(mode='supervised')
    del doc['expires_at']
    effective = policy_dir(doc)
    assert effective.state == policy.STATE_ACTIVE
    assert effective.mode == policy.SUPERVISED


def test_the_cache_sees_a_new_document(policy_dir, tmp_path, keys):
    first = policy_dir(_doc())
    (tmp_path / 'policy.json').write_text(json.dumps(_doc(serial=4), indent=2))
    # Until the new signature lands, the stale one no longer matches.
    policy.reset_cache()
    assert policy.load(now=NOW).state == policy.STATE_INVALID
    (tmp_path / 'policy.json.sig').unlink()  # ssh-keygen will not overwrite it unasked
    _sign(keys['good'], tmp_path / 'policy.json')
    second = policy.load(now=NOW)
    assert second.policy_hash != first.policy_hash
    assert second.document['serial'] == 4


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------

def test_envelope_allows_only_what_it_lists(policy_dir):
    effective = policy_dir(_doc())
    policy.check('SWD', 'flash', effective=effective)
    policy.check('VDD', 'set', effective=effective)
    policy.check('GPIO1', 'write', effective=effective)        # 'any'
    refused = _denied(effective, 'SWD', 'erase')
    assert refused.rule == policy.RULE_NOT_IN_ENVELOPE
    assert refused.bound == ['flash', 'reset']
    body = refused.as_dict()
    assert body['reason'] == 'policy_denied'
    assert body['net'] == 'SWD' and body['action'] == 'erase'
    assert body['mode'] == 'envelope' and body['policy_hash'] == effective.policy_hash
    assert _denied(effective, 'UNLISTED', 'set').bound == []


def test_turning_off_is_always_allowed_except_on_a_protected_net(policy_dir):
    effective = policy_dir(_doc())
    policy.check('UNLISTED', 'disable', effective=effective)
    assert _denied(effective, 'HUB3', 'disable').rule == policy.RULE_PROTECTED_NET


def test_an_unidentified_net_is_refused_outside_supervised(policy_dir):
    effective = policy_dir(_doc())
    assert _denied(effective, None, 'set').rule == policy.RULE_NET_UNIDENTIFIED
    effective = policy_dir(_doc(mode='autonomous'))
    assert _denied(effective, None, 'set').rule == policy.RULE_NET_UNIDENTIFIED
    effective = policy_dir(_doc(mode='supervised'))
    policy.check(None, 'set', effective=effective)


def test_autonomous_allows_everything_but_protected_nets(policy_dir):
    effective = policy_dir(_doc(mode='autonomous'))
    policy.check('UNLISTED', 'flash', effective=effective)
    policy.check('VDD', 'set', effective=effective)
    assert _denied(effective, 'HUB3', 'cycle').rule == policy.RULE_PROTECTED_NET


def test_supervised_with_protected_nets(policy_dir):
    doc = _doc(mode='supervised')
    effective = policy_dir(doc)
    policy.check('UNLISTED', 'flash', effective=effective)
    assert _denied(effective, 'HUB3', 'enable').rule == policy.RULE_PROTECTED_NET


def test_python_in_envelope_mode(policy_dir):
    effective = policy_dir(_doc())
    policy.check_python(300, effective=effective)
    policy.check_python(600, effective=effective)
    for timeout in (None, 0, 601):
        with pytest.raises(policy.PolicyDenied) as caught:
            policy.check_python(timeout, effective=effective)
        assert caught.value.rule == policy.RULE_JOB_TOO_LONG
        assert caught.value.bound == 600

    effective = policy_dir(_doc(python={}))
    with pytest.raises(policy.PolicyDenied) as caught:
        policy.check_python(60, effective=effective)
    assert caught.value.rule == policy.RULE_PYTHON_NOT_ALLOWED


def test_python_in_autonomous_and_supervised_modes(policy_dir):
    policy.check_python(None, effective=policy_dir(_doc(mode='autonomous', python={})))
    with pytest.raises(policy.PolicyDenied):
        policy.check_python(60, effective=policy_dir(
            _doc(mode='autonomous', python={'allowed': False})))
    policy.check_python(None, effective=policy_dir(_doc(mode='supervised')))


# ---------------------------------------------------------------------------
# Limits and bindings
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('saved, expected', [
    ({'max_voltage': 5.0}, {'max_voltage': 3.6}),
    ({'max_voltage': 3.0}, {'max_voltage': 3.0}),
    (None, {'max_voltage': 3.6}),
    ({'max_current': 0.5}, {'max_current': 0.5, 'max_voltage': 3.6}),
])
def test_the_stricter_limit_wins(policy_dir, saved, expected):
    effective = policy_dir(_doc())
    assert policy.effective_limits('VDD', saved, effective=effective) == expected


def test_allow_destructive_false_on_either_side_wins(policy_dir):
    doc = _doc()
    doc['net_bindings']['SWD'] = {'role': 'debug', 'safety_limits': {'allow_destructive': False}}
    effective = policy_dir(doc)
    assert policy.effective_limits('SWD', {'allow_destructive': True},
                                   effective=effective)['allow_destructive'] is False


def test_no_policy_leaves_saved_limits_alone(policy_dir):
    effective = policy_dir(signers=False)
    assert policy.effective_limits('VDD', {'max_voltage': 5.0},
                                   effective=effective) == {'max_voltage': 5.0}
    assert policy.binding_for('VDD', effective=effective) is None


def test_measurement_roles_are_not_gated():
    assert not policy.role_is_gated('scope')
    assert not policy.role_is_gated('adc')
    assert policy.role_is_gated('power-supply')
    assert policy.role_is_gated(None)
    assert policy.role_is_gated('some-custom-driver')


def test_a_refusal_survives_the_trip_through_http():
    original = policy.PolicyDenied('not_in_envelope', 'no', net='VDD', action='set',
                                   mode='envelope', policy_hash='sha256:x', bound=['enable'])
    rebuilt = policy.PolicyDenied.from_dict(original.as_dict())
    assert rebuilt.as_dict() == original.as_dict()
    assert rebuilt.exit_code == 11


def test_summary_shape(policy_dir):
    summary = policy_dir(_doc()).summary()
    assert set(summary) == {'state', 'mode', 'hash', 'serial', 'issued_at', 'expires_at',
                            'source', 'issuer', 'error'}
    assert summary['serial'] == 3


def test_load_rereads_when_time_passes(policy_dir):
    policy_dir(_doc())
    assert policy.load(now=NOW).state == policy.STATE_ACTIVE
    assert policy.load(now=NOW + dt.timedelta(hours=8)).state == policy.STATE_EXPIRED


def test_env_points_at_the_directory(tmp_path, monkeypatch):
    monkeypatch.setenv(policy.POLICY_DIR_ENV, str(tmp_path))
    assert policy.policy_dir() == str(tmp_path)
    monkeypatch.delenv(policy.POLICY_DIR_ENV)
    assert policy.policy_dir() == '/etc/lager-policy'
    assert os.path.basename(policy.DEFAULT_POLICY_DIR) == 'lager-policy'
