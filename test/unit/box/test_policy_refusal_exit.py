# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Refusals on the box: exit 11, the 502's refusal reason, and the safe-state restore.

* An uncaught refusal ends a script that imported ``lager`` with exit 11
  (``policy_denied``), after its cleanup, the same way a bench fault ends
  with 12: a :class:`lager.policy.PolicyDenied`, a ``lager.safety`` refusal
  (``SafetyViolation`` and the other ``safety_*`` reasons), or an
  ``/invoke`` reply carrying either. A CLI box-script run gets one
  ``{"policy_denied": ...}`` line on stderr.
* A 502 for a safety-limit refusal carries the refusal's ``reason`` in its
  ``fault`` object; the CLI exits 11 on it. hardware_service's own policy
  refusal reaches a :9000 route as a 403 with ``reason: policy_denied``.
* A safe-state restore is checked against the bench policy step by step:
  a refused step is reported, not run, and a protected net is never restored.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from unittest.mock import patch

import pytest
from flask import Flask

BOX_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box'))


def _run_script(tmp_path, body, env=None):
    script = tmp_path / 'script.py'
    script.write_text(textwrap.dedent(body))
    full_env = {k: v for k, v in os.environ.items()
                if k not in ('LAGER_PRESERVE_EXCEPTHOOK', 'LAGER_COMMAND_DATA',
                             'LAGER_HOST_MODULE_FOLDER')}
    full_env['PYTHONPATH'] = BOX_DIR + os.pathsep + full_env.get('PYTHONPATH', '')
    full_env.update(env or {})
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                          env=full_env, timeout=60, cwd=str(tmp_path))


_RAISE_POLICY = ('from lager.policy import PolicyDenied; '
                 'raise PolicyDenied("not_in_envelope", "Refused set on net \'VDD\'", '
                 'net="VDD", action="set", mode="envelope")')
_RAISE_LIMIT = ('from lager.safety import SafetyViolation; '
                'raise SafetyViolation("VDD", "max_voltage", 3.6, 5.0, "set_voltage")')


class TestScriptExit:
    @pytest.mark.parametrize('raise_line', [
        _RAISE_POLICY,
        _RAISE_LIMIT,
        'from lager.safety import ProtectionOffRefused; '
        'raise ProtectionOffRefused("VDD", "max_voltage", 3.6, "disable_ovp")',
        'from lager.safety import RateLimitExceeded; '
        'raise RateLimitExceeded("VDD", "set_voltage", 10, 1.0)',
        'from lager.safety import DestructiveOperationRefused; '
        'raise DestructiveOperationRefused("SWD", "erase")',
        'from lager.nets.device import DeviceError; '
        'raise DeviceError({"error": "over limit", "reason": "safety_limit_exceeded"})',
        'from lager.nets.device import DeviceError; '
        'raise DeviceError({"error": "no", "reason": "policy_denied", "rule": "protected_net"})',
    ])
    def test_refusals_exit_11(self, tmp_path, raise_line):
        result = _run_script(tmp_path, f'''
            import lager
            try:
                {raise_line}
            finally:
                print("FINALLY", flush=True)
        ''')
        assert result.returncode == 11, result.stdout + result.stderr
        assert 'FINALLY' in result.stdout
        assert 'policy_denied' not in result.stderr

    @pytest.mark.parametrize('raise_line', [
        'assert 3.1 == 3.3, "rail low"',
        'raise ValueError("bad arg")',
    ])
    def test_other_errors_keep_their_codes(self, tmp_path, raise_line):
        result = _run_script(tmp_path, f'''
            import lager
            {raise_line}
        ''')
        assert result.returncode == 1, result.stdout + result.stderr

    def test_a_bench_fault_still_exits_12(self, tmp_path):
        result = _run_script(tmp_path, '''
            import lager
            from lager.nets.device import DeviceError
            raise DeviceError({"error": "no reply"})
        ''')
        assert result.returncode == 12

    def test_command_data_run_gets_the_refusal_line(self, tmp_path):
        result = _run_script(tmp_path, f'''
            import lager
            {_RAISE_LIMIT}
        ''', env={'LAGER_COMMAND_DATA': '{}'})
        assert result.returncode == 11
        lines = [l for l in result.stderr.splitlines() if l.startswith('{"policy_denied"')]
        assert len(lines) == 1
        body = json.loads(lines[0])['policy_denied']
        assert body['reason'] == 'safety_limit_exceeded'
        assert body['net'] == 'VDD' and body['limit'] == 3.6 and body['requested'] == 5.0

    def test_policy_line_names_the_rule(self, tmp_path):
        result = _run_script(tmp_path, f'''
            import lager
            {_RAISE_POLICY}
        ''', env={'LAGER_COMMAND_DATA': '{}'})
        assert result.returncode == 11
        line = [l for l in result.stderr.splitlines() if l.startswith('{"policy_denied"')][0]
        body = json.loads(line)['policy_denied']
        assert body['reason'] == 'policy_denied' and body['rule'] == 'not_in_envelope'

    def test_caught_refusal_exits_normally(self, tmp_path):
        result = _run_script(tmp_path, f'''
            import lager
            from lager.safety import SafetyViolation
            try:
                {_RAISE_LIMIT}
            except SafetyViolation:
                print("handled")
        ''')
        assert result.returncode == 0 and 'handled' in result.stdout


class TestPolicyRefusal:
    def test_shapes(self):
        from lager.core import policy_refusal
        from lager.nets.device import DeviceError
        from lager.safety import SafetyViolation
        assert policy_refusal(ValueError('x')) is None
        assert policy_refusal(DeviceError(b'raw bytes')) is None
        assert policy_refusal(DeviceError({'error': 'x'})) is None
        body = policy_refusal(SafetyViolation('VDD', 'max_voltage', 3.6, 5.0, 'set_voltage'))
        assert body['reason'] == 'safety_limit_exceeded' and body['error']

    def test_never_raises(self):
        from lager.core import policy_refusal

        class Broken(Exception):
            def as_dict(self):
                raise RuntimeError('boom')
        assert policy_refusal(Broken()) is None


# ---------------------------------------------------------------------------
# The 502's refusal reason
# ---------------------------------------------------------------------------

class TestFaultReason:
    def test_refusal_reason(self):
        from lager.http_handlers.bench_fault import refusal_reason
        from lager.nets.device import DeviceError
        assert refusal_reason(DeviceError({'reason': 'safety_limit_exceeded'})) == \
            'safety_limit_exceeded'
        assert refusal_reason(DeviceError({'reason': 'other'})) is None
        assert refusal_reason(DeviceError(b'x')) is None
        assert refusal_reason(ValueError('x')) is None

    def test_fault_body_carries_it(self):
        from lager.http_handlers.bench_fault import fault_body
        assert fault_body('VDD', 'power-supply', False, reason='safety_limit_exceeded') == {
            'bench_fault': False, 'net': 'VDD', 'role': 'power-supply',
            'reason': 'safety_limit_exceeded'}
        assert 'reason' not in fault_body('VDD', 'power-supply', False)


@pytest.fixture
def net_command_post():
    from lager.http_handlers import net_command
    app = Flask(__name__)
    net_command.register_net_command_routes(app)
    client = app.test_client()

    def _post(exc):
        def handler(netname, role, action, params):
            raise exc
        with patch.object(net_command, '_resolve_role', return_value='power-supply'), \
                patch.dict(net_command.ROLE_ACTIONS, {'power-supply': handler}), \
                patch('lager.nets.net.Net.get_local_nets', return_value=[]):
            resp = client.post('/net/command', json={'netname': 'VDD', 'action': 'voltage'})
        return resp.status_code, resp.get_json()

    return _post


class TestNetCommandRefusals:
    def test_policy_refusal_from_hardware_service_is_403(self, net_command_post):
        from lager.policy import PolicyDenied
        status, body = net_command_post(PolicyDenied(
            'binding_mismatch', 'Refused set', net='VDD', action='set', mode='envelope'))
        assert status == 403
        assert body['reason'] == 'policy_denied' and body['rule'] == 'binding_mismatch'

    def test_safety_refusal_reason_on_the_502(self, net_command_post):
        from lager.nets.device import DeviceError
        status, body = net_command_post(
            DeviceError({'error': 'over', 'reason': 'safety_limit_exceeded'}))
        assert status == 502
        assert body['fault']['reason'] == 'safety_limit_exceeded'
        assert body['fault']['bench_fault'] is False


class _Proxy:
    def __init__(self, exc):
        self.exc = exc

    def __getattr__(self, name):
        def call(*a, **k):
            raise self.exc
        return call


@pytest.mark.parametrize('module,route,resolver,returns,action', [
    ('supply', '/supply/command', '_resolve_supply_proxy', 3, 'enable'),
    ('battery', '/battery/command', '_resolve_battery_proxy', 2, 'enable_battery'),
])
class TestPowerRoutes:
    def _post(self, module, route, resolver, returns, action, exc):
        import importlib
        mod = importlib.import_module(f'lager.http_handlers.{module}')
        app = Flask(__name__)
        register = getattr(mod, f'register_{module}_routes')
        register(app)
        proxy = _Proxy(exc)
        value = (proxy, 1, {}) if returns == 3 else (proxy, 1)
        with patch.object(mod, resolver, return_value=value), \
                patch('lager.nets.net.Net.get_local_nets', return_value=[]):
            resp = app.test_client().post(route, json={'netname': 'VDD', 'action': action})
        return resp.status_code, resp.get_json()

    def test_safety_refusal_names_its_reason(self, module, route, resolver, returns, action):
        from lager.nets.device import DeviceError
        status, body = self._post(module, route, resolver, returns, action,
                                  DeviceError({'error': 'over', 'reason': 'safety_limit_exceeded'}))
        assert body['success'] is False
        assert body['fault']['reason'] == 'safety_limit_exceeded'
        assert status in (200, 502)

    def test_policy_refusal_is_403(self, module, route, resolver, returns, action):
        from lager.policy import PolicyDenied
        status, body = self._post(module, route, resolver, returns, action,
                                  PolicyDenied('binding_mismatch', 'Refused enable', net='VDD'))
        assert status == 403 and body['reason'] == 'policy_denied'


# ---------------------------------------------------------------------------
# The safe-state restore under a policy
# ---------------------------------------------------------------------------

def _net(name, role, value):
    return {'name': name, 'role': role, 'instrument': 'x', 'safe_state': value}


def _policy(mode, *, nets=None, protected=()):
    from lager import policy
    return policy.EffectivePolicy(state=policy.STATE_ACTIVE, mode=mode, policy_hash='h',
                                  protected=frozenset(protected), nets=nets or {})


class TestSafeStateUnderPolicy:
    def _apply(self, effective, nets):
        from lager import policy, safe_state
        calls = []
        executors = {key: (lambda name, key=key: calls.append((name, key[1])))
                     for key in safe_state.DEFAULT_EXECUTORS}
        with patch.object(policy, 'load', return_value=effective):
            report = safe_state.apply(nets, reason='job-end', executors=executors)
        return report, calls

    def test_no_policy_restores_everything(self):
        from lager import policy
        report, calls = self._apply(policy.EffectivePolicy(),
                                    [_net('VDD', 'power-supply', 'off'), _net('EN', 'gpio', 'high')])
        assert report['ok'] is True and calls == [('VDD', 'off'), ('EN', 'high')]

    def test_envelope_refuses_a_level_it_does_not_list(self):
        report, calls = self._apply(
            _policy('envelope', nets={'VDD': ['set']}),
            [_net('VDD', 'power-supply', 'off'), _net('EN', 'gpio', 'high')])
        # Off is always allowed; driving EN is a write the envelope does not list.
        assert calls == [('VDD', 'off')]
        refused = [n for n in report['nets'] if n['name'] == 'EN'][0]
        assert refused['ok'] is False
        assert refused['error'] == 'refused by the bench policy (not_in_envelope)'
        assert report['ok'] is False

    def test_envelope_allows_a_listed_write(self):
        report, calls = self._apply(
            _policy('envelope', nets={'EN': ['write']}), [_net('EN', 'gpio', 'low')])
        assert report['ok'] is True and calls == [('EN', 'low')]

    def test_a_protected_net_is_never_restored(self):
        report, calls = self._apply(
            _policy('autonomous', protected=['VDD']), [_net('VDD', 'power-supply', 'off')])
        assert calls == []
        assert report['nets'][0]['error'] == 'refused by the bench policy (protected_net)'

    def test_supervised_keeps_todays_restore(self):
        report, calls = self._apply(_policy('supervised'), [_net('EN', 'gpio', 'high')])
        assert report['ok'] is True and calls == [('EN', 'high')]

    def test_a_broken_policy_check_is_reported_not_raised(self):
        from lager import policy, safe_state
        with patch.object(policy, 'check', side_effect=RuntimeError('boom')):
            report = safe_state.apply([_net('EN', 'gpio', 'high')], reason='cli',
                                      executors={('gpio', 'high'): lambda name: None})
        assert report['nets'][0]['ok'] is False
        assert 'could not check the bench policy' in report['nets'][0]['error']


def test_debug_service_sends_the_destructive_refusals_reason():
    # The CLI exits 11 on a 403 whose reason starts with safety_; a bare
    # {"error": ...} body would leave `lager debug flash` at exit 1.
    with open(os.path.join(BOX_DIR, 'lager', 'debug', 'service.py')) as f:
        source = f.read()
    assert 'send_error_response(403, str(refused))' not in source
    assert source.count("send_json_response(403, {**refused.as_dict(), 'status': 'error'})") == 2
