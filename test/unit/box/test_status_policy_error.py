# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""A bench policy that cannot be read is reported without its exception text.

``GET /status``, ``GET /policy`` and the policy's refusals carry the policy's
``error``. When the files cannot be read or ``policy.json`` is not JSON, that
error is a fixed sentence and the exception goes to the box log only: its text
can carry file paths and parser internals. The summary keeps its keys and
shape. A safe-state restore whose policy check fails says so the same way.
"""

import json
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _make_module(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__getattr__ = lambda attr: MagicMock()  # type: ignore[method-assign]
    return mod


def _stub(dotted: str) -> None:
    parts = dotted.split('.')
    for i in range(1, len(parts) + 1):
        key = '.'.join(parts[:i])
        if key not in sys.modules:
            sys.modules[key] = _make_module(key)


_HARDWARE_STUBS = [
    'pyvisa', 'pyvisa.constants', 'pyvisa_py',
    'usb', 'usb.util', 'usb.core',
    'pigpio', 'labjack', 'labjack.ljm', 'nidaqmx',
    'phidget22', 'phidget22.Phidget', 'phidget22.Net',
    'bleak', 'picoscope',
    'serial', 'serial.tools', 'serial.tools.list_ports',
    'spidev', 'smbus', 'smbus2', 'RPi', 'RPi.GPIO', 'gpiod',
    'flask_socketio',
]
for _dep in _HARDWARE_STUBS:
    _stub(_dep)

_BOX_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box')
)
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager import box_http_server, policy, safe_state  # noqa: E402

SECRET = '/etc/lager-policy/policy.json: [Errno 13] Permission denied'


class StatusPolicyErrorTest(unittest.TestCase):
    def setUp(self):
        self.client = box_http_server.app.test_client()

    def test_a_failing_summary_gives_a_fixed_error(self):
        with patch.object(policy, 'summary', side_effect=PermissionError(SECRET)), \
                self.assertLogs(box_http_server.logger, level='WARNING') as logs:
            resp = self.client.get('/status')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['policy'], {
            'state': 'invalid', 'mode': 'supervised',
            'error': 'policy could not be read; see the box log'})
        self.assertNotIn('Permission denied', resp.get_data(as_text=True))
        self.assertNotIn('Errno', resp.get_data(as_text=True))
        # The detail is in the box log instead.
        self.assertIn('Permission denied', '\n'.join(logs.output))

    def test_the_server_literal_matches_the_policy_module(self):
        self.assertEqual(box_http_server._POLICY_UNREADABLE, policy.UNREADABLE_ERROR)


class LoadErrorTest(unittest.TestCase):
    def setUp(self):
        policy.reset_cache()
        self.addCleanup(policy.reset_cache)

    def _summary_keys(self):
        return set(policy.EffectivePolicy().summary())

    def test_an_unreadable_directory_gives_a_fixed_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as base, \
                patch.dict(os.environ, {policy.POLICY_DIR_ENV: base}), \
                patch.object(policy, '_read', side_effect=PermissionError(SECRET)), \
                self.assertLogs(policy.logger, level='WARNING') as logs:
            summary = policy.summary()
            view = policy.public_view()
        self.assertEqual(summary['state'], policy.STATE_INVALID)
        self.assertEqual(summary['error'], policy.UNREADABLE_ERROR)
        self.assertEqual(set(summary), self._summary_keys())
        for body in (summary, view):
            self.assertNotIn('Permission denied', json.dumps(body, default=str))
        self.assertIn('Permission denied', '\n'.join(logs.output))

    def test_invalid_json_gives_a_fixed_error(self):
        with patch.object(policy, 'parse_allowed_signers', return_value=['key']), \
                patch.object(policy, 'verify_signature', return_value='key'), \
                self.assertLogs(policy.logger, level='WARNING') as logs:
            effective = policy.evaluate('signers', b'{not json', 'sig')
        self.assertEqual(effective.state, policy.STATE_INVALID)
        self.assertEqual(effective.error, policy.NOT_JSON_ERROR)
        self.assertTrue(effective.policy_hash.startswith('sha256:'))
        self.assertNotIn('Expecting', effective.error)
        self.assertIn('Expecting', '\n'.join(logs.output))

    def test_the_refusal_text_carries_the_fixed_error(self):
        effective = policy.EffectivePolicy(state=policy.STATE_INVALID,
                                           error=policy.UNREADABLE_ERROR)
        with self.assertRaises(policy.PolicyDenied) as caught:
            policy.check('VDD', 'set', effective=effective)
        self.assertIn(policy.UNREADABLE_ERROR, str(caught.exception))


class SafeStateCheckErrorTest(unittest.TestCase):
    def test_a_failed_check_is_reported_without_its_exception(self):
        with patch.object(policy, 'check', side_effect=RuntimeError(SECRET)):
            report = safe_state.apply(
                [{'name': 'EN', 'role': 'gpio', 'instrument': 'x', 'safe_state': 'high'}],
                reason='cli', executors={('gpio', 'high'): lambda name: None})
        entry = report['nets'][0]
        self.assertFalse(entry['ok'])
        self.assertEqual(entry['error'], 'could not check the bench policy; see the box log')


if __name__ == '__main__':
    unittest.main()
