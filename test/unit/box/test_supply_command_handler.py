# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the supply HTTP command handler
(box/lager/http_handlers/supply.py — POST /supply/command).

Covers the v0.32.0 regressions found in hardware testing:
  - `set_mode` was not in the action chain, so `lager supply <net> set`
    always returned 400 "Unknown action: set_mode".
  - `--ocp`/`--ovp` on voltage/current were silently discarded (the handler
    read only params['value']), leaving protection limits unset.
  - clear_ocp/clear_ovp passed a channel= kwarg the EA driver doesn't
    accept; the handler now uses the uniform clear_ocp()/clear_ovp()
    driver wrappers.
"""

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

from flask import Flask  # noqa: E402
from lager.exceptions import SupplyBackendError  # noqa: E402
from lager.http_handlers import supply as supply_handler  # noqa: E402
from lager.nets.device import DeviceError  # noqa: E402
from lager.power.supply.ea import EA  # noqa: E402
from lager.power.supply.keithley import Keithley2281S  # noqa: E402
from lager.power.supply.keysight_e36000 import KeysightE36000  # noqa: E402
from lager.power.supply.rigol_dp700 import RigolDP700  # noqa: E402
from lager.power.supply.rigol_dp800 import RigolDP800  # noqa: E402


class FakeSupply:
    """Records driver calls the way the hardware_service Device proxy would."""

    def __init__(self):
        self.calls = []

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def voltage(self, value=None, ocp=None, ovp=None):
        self._record('voltage', value=value, ocp=ocp, ovp=ovp)

    def current(self, value=None, ocp=None, ovp=None):
        self._record('current', value=value, ocp=ocp, ovp=ovp)

    def set_mode(self, *args, **kwargs):
        self._record('set_mode', *args, **kwargs)

    def clear_ocp(self, *args, **kwargs):
        self._record('clear_ocp', *args, **kwargs)

    def clear_ovp(self, *args, **kwargs):
        self._record('clear_ovp', *args, **kwargs)

    def set_overvoltage_protection_value(self, value, channel=None):
        self._record('set_overvoltage_protection_value', value, channel=channel)

    def enable_overvoltage_protection(self, channel=None):
        self._record('enable_overvoltage_protection', channel=channel)

    def set_overcurrent_protection_value(self, value, channel=None):
        self._record('set_overcurrent_protection_value', value, channel=channel)

    def enable_overcurrent_protection(self, channel=None):
        self._record('enable_overcurrent_protection', channel=channel)

    def disable_ocp(self, channel=None):
        self._record('disable_ocp', channel=channel)

    def disable_ovp(self, channel=None):
        self._record('disable_ovp', channel=channel)

    def get_channel_voltage(self, source=None):
        self._record('get_channel_voltage', source=source)
        return 5.0

    def get_channel_current(self, source=None):
        self._record('get_channel_current', source=source)
        return 1.0

    def get_monitor_state(self, channel=None):
        self._record('get_monitor_state', channel=channel)
        return dict(self.monitor_state)

    def named(self, name):
        return [c for c in self.calls if c[0] == name]

    # Default monitor state: output off, so nothing is measurable.
    monitor_state = {
        'voltage': None, 'current': None, 'power': None,
        'enabled': False, 'mode': 'CV',
        'voltage_set': 5.0, 'current_set': 1.0,
        'voltage_max': 32.0, 'current_max': 5.0,
        'ocp_limit': 2.0, 'ocp_tripped': False,
        'ovp_limit': 6.0, 'ovp_tripped': False,
    }


class SupplyCommandHandlerTest(unittest.TestCase):
    VOLTAGE_MAX = 32.0
    CURRENT_MAX = 5.0
    # Protection maxima above the rating, as a DP800 reports them.
    OVP_MAX = 35.2
    OCP_MAX = 5.5

    def setUp(self):
        app = Flask(__name__)
        supply_handler.register_supply_routes(app)
        self.client = app.test_client()
        self.supply = FakeSupply()

        self._orig_resolve_proxy = supply_handler._resolve_supply_proxy
        self._orig_resolve_net = supply_handler.resolve_net_proxy
        supply_handler._resolve_supply_proxy = lambda netname: (
            self.supply, 1, {
                'voltage_max': self.VOLTAGE_MAX, 'current_max': self.CURRENT_MAX,
                'ovp_max': self.OVP_MAX, 'ocp_max': self.OCP_MAX,
            }
        )

        # Skip the cross-role conflict lookup (no saved nets in tests).
        def _no_net(netname, role, error_class):
            raise SupplyBackendError('no saved nets in test')
        supply_handler.resolve_net_proxy = _no_net

    def tearDown(self):
        supply_handler._resolve_supply_proxy = self._orig_resolve_proxy
        supply_handler.resolve_net_proxy = self._orig_resolve_net

    def _post(self, action, params=None):
        return self.client.post('/supply/command', json={
            'netname': 'supply1',
            'action': action,
            'params': params or {},
        })

    # ---- set_mode -----------------------------------------------------

    def test_set_mode_invokes_driver(self):
        resp = self._post('set_mode')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()['success'])
        self.assertEqual(len(self.supply.named('set_mode')), 1)

    # ---- voltage / current protections --------------------------------

    def test_voltage_forwards_ocp_and_ovp(self):
        resp = self._post('voltage', {'value': 5.0, 'ocp': 2.0, 'ovp': 6.0})
        self.assertEqual(resp.status_code, 200)
        (_, _, kwargs), = self.supply.named('voltage')
        self.assertEqual(kwargs, {'value': 5.0, 'ocp': 2.0, 'ovp': 6.0})
        message = resp.get_json()['message']
        self.assertIn('5.0V', message)
        self.assertIn('OCP 2.0A', message)
        self.assertIn('OVP 6.0V', message)

    def test_voltage_with_only_protection_applies_it(self):
        # `lager supply <net> voltage --ovp 6` (no value) must apply the
        # protection rather than falling into the read path.
        resp = self._post('voltage', {'value': None, 'ovp': 6.0})
        self.assertEqual(resp.status_code, 200)
        (_, _, kwargs), = self.supply.named('voltage')
        self.assertEqual(kwargs, {'value': None, 'ocp': None, 'ovp': 6.0})
        self.assertFalse(self.supply.named('get_channel_voltage'))

    def test_voltage_read_path_unchanged(self):
        resp = self._post('voltage')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.supply.named('voltage'))
        self.assertEqual(len(self.supply.named('get_channel_voltage')), 1)

    def test_current_forwards_ocp_and_ovp(self):
        resp = self._post('current', {'value': 1.5, 'ocp': 2.0})
        self.assertEqual(resp.status_code, 200)
        (_, _, kwargs), = self.supply.named('current')
        self.assertEqual(kwargs, {'value': 1.5, 'ocp': 2.0, 'ovp': None})

    def test_ovp_beyond_protection_maximum_rejected(self):
        resp = self._post('voltage', {'value': 5.0, 'ovp': self.OVP_MAX + 1})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('OVP maximum', resp.get_json()['error'])
        self.assertFalse(self.supply.named('voltage'))

    def test_ocp_beyond_protection_maximum_rejected(self):
        resp = self._post('current', {'value': 1.0, 'ocp': self.OCP_MAX + 1})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('OCP maximum', resp.get_json()['error'])
        self.assertFalse(self.supply.named('current'))

    def test_protection_above_rating_restores_factory_limits(self):
        # A DP800 ships with OVP/OCP at 110% of the rating; once lowered,
        # `lager supply` must be able to put them back (#732).
        resp = self._post('voltage', {'value': None, 'ovp': self.OVP_MAX})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        resp = self._post('current', {'value': None, 'ocp': self.OCP_MAX})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        resp = self._post('ovp', {'value': self.OVP_MAX})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        resp = self._post('ocp', {'value': self.OCP_MAX})
        self.assertEqual(resp.status_code, 200, resp.get_json())

    def test_setpoint_still_bounded_by_rating(self):
        resp = self._post('voltage', {'value': self.VOLTAGE_MAX + 1})
        self.assertEqual(resp.status_code, 400)
        resp = self._post('current', {'value': self.CURRENT_MAX + 0.1})
        self.assertEqual(resp.status_code, 400)

    def test_driver_without_protection_maxima_falls_back_to_rating(self):
        class Rated:
            def get_channel_limits(self, channel):
                return {'voltage_max': 30.0, 'current_max': 3.0}
        limits = supply_handler._read_limits(Rated(), 1)
        self.assertEqual((limits['ovp_max'], limits['ocp_max']), (30.0, 3.0))

    # ---- clear_ocp / clear_ovp ----------------------------------------

    def test_clear_ocp_uses_uniform_wrapper_without_channel(self):
        resp = self._post('clear_ocp')
        self.assertEqual(resp.status_code, 200)
        (_, args, kwargs), = self.supply.named('clear_ocp')
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {})

    def test_clear_ovp_uses_uniform_wrapper_without_channel(self):
        resp = self._post('clear_ovp')
        self.assertEqual(resp.status_code, 200)
        (_, args, kwargs), = self.supply.named('clear_ovp')
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {})

    # ---- state: a failed or absent measurement must read as n/a --------

    def test_state_renders_missing_measurements_as_na(self):
        """REGRESSION: with the output off there is nothing to measure, so the
        driver reports None. The message must say "n/a", not echo the
        setpoints back as if they had been measured -- `Set: 5.0V/1.0A,
        Measured: 5.0V/1.0A` for a disabled output is physically impossible
        and reads as confirmation the supply is working."""
        resp = self._post('state')
        self.assertEqual(resp.status_code, 200)
        msg = resp.get_json()['message']

        self.assertIn('Measured: n/a/n/a', msg)
        # Setpoints are known and still reported.
        self.assertIn('Set: 5.0V/1.0A', msg)
        self.assertIn('OFF', msg)

    def test_state_renders_real_measurements_when_present(self):
        """The n/a path must not swallow genuine readings."""
        self.supply.monitor_state = dict(
            FakeSupply.monitor_state,
            enabled=True, voltage=3.29, current=0.49, power=1.61,
        )
        resp = self._post('state')
        self.assertEqual(resp.status_code, 200)
        msg = resp.get_json()['message']

        self.assertIn('Measured: 3.29V/0.49A', msg)
        self.assertIn('ON', msg)
        self.assertNotIn('n/a', msg)

    # ---- protection off -----------------------------------------------

    def test_disable_ocp_reaches_the_driver_with_the_channel(self):
        resp = self._post('disable_ocp')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body['success'])
        self.assertIn('OCP off', body['message'])
        self.assertEqual(self.supply.named('disable_ocp'),
                         [('disable_ocp', (), {'channel': 1})])
        self.assertEqual(self.supply.named('disable_ovp'), [])

    def test_disable_ovp_reaches_the_driver_with_the_channel(self):
        resp = self._post('disable_ovp')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('OVP off', resp.get_json()['message'])
        self.assertEqual(self.supply.named('disable_ovp'),
                         [('disable_ovp', (), {'channel': 1})])

    def test_interlock_refusal_comes_back_as_its_own_sentence(self):
        sentence = "Refused disable_ovp on net 'supply1': this net has a max_voltage of 4.3"
        self.supply.disable_ovp = MagicMock(side_effect=DeviceError(
            {'error': sentence, 'reason': 'safety_protection_off_refused'}))
        resp = self._post('disable_ovp')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json(), {'success': False, 'error': sentence})

    def test_driver_refusal_loses_the_invoke_prefix(self):
        self.supply.disable_ocp = MagicMock(side_effect=DeviceError(
            {'error': 'Function call failed: EA cannot turn OCP off', 'details': 'tb'}))
        resp = self._post('disable_ocp')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()['error'], 'EA cannot turn OCP off')

    # ---- guardrails ---------------------------------------------------

    def test_unknown_action_still_400(self):
        resp = self._post('warp_drive')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Unknown action', resp.get_json()['error'])

    # ---- request validation -------------------------------------------

    def _post_raw(self, body):
        return self.client.post('/supply/command', data=body,
                                content_type='application/json')

    def test_nan_setpoint_does_not_slip_past_the_limit(self):
        # NaN compares False against every limit, so it skipped the
        # "exceeds hardware limit" check and reached the driver.
        for action in ('voltage', 'current', 'ocp', 'ovp'):
            resp = self._post_raw(
                '{"netname": "supply1", "action": "%s",'
                ' "params": {"value": NaN}}' % action)
            self.assertEqual(resp.status_code, 400, action)
            self.assertFalse(resp.get_json()['success'])
        self.assertEqual(self.supply.calls, [])

    def test_nan_protection_limit_rejected(self):
        resp = self._post_raw(
            '{"netname": "supply1", "action": "voltage",'
            ' "params": {"value": 3.3, "ovp": NaN}}')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.supply.calls, [])

    def test_non_numeric_value_is_400_not_500(self):
        for value in ('5', True, [1], {'v': 1}):
            resp = self._post('voltage', {'value': value})
            self.assertEqual(resp.status_code, 400, value)
            self.assertIn('value', resp.get_json()['error'])
        self.assertEqual(self.supply.calls, [])

    def test_malformed_body_is_400_not_500(self):
        for body in ('{bad', 'not json'):
            resp = self._post_raw(body)
            self.assertEqual(resp.status_code, 400, body)
            self.assertEqual(resp.get_json(), {
                'success': False, 'error': 'Request body is not valid JSON'})

    def test_non_object_body_is_400_not_500(self):
        for body in ('null', '[1]', '"voltage"', '42'):
            resp = self._post_raw(body)
            self.assertEqual(resp.status_code, 400, body)
            self.assertEqual(resp.get_json()['error'],
                             'Request body must be a JSON object', body)

    def test_non_object_params_is_400_not_500(self):
        for params in ([3.3], '3.3', 3.3):
            resp = self.client.post('/supply/command', json={
                'netname': 'supply1', 'action': 'voltage', 'params': params,
            })
            self.assertEqual(resp.status_code, 400, params)
            self.assertEqual(resp.get_json()['error'],
                             'params must be a JSON object')
        self.assertEqual(self.supply.calls, [])

    def test_integer_value_still_accepted(self):
        resp = self._post('voltage', {'value': 5})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.supply.named('voltage')[0][2]['value'], 5)


class _FakeSocketIO:
    """Captures the handlers register_supply_socketio defines."""

    def __init__(self):
        self.handlers = {}

    def on(self, event, namespace=None):
        def register(fn):
            self.handlers[event] = fn
            return fn
        return register

    def __getattr__(self, name):
        return MagicMock()


class SupplySocketCommandTest(unittest.TestCase):
    """The Socket.IO supply_command path refuses what the HTTP route does."""

    SID = 'sid-test'

    def setUp(self):
        sio = _FakeSocketIO()
        supply_handler.register_supply_socketio(sio)
        self.handle = sio.handlers['supply_command']
        self.supply = FakeSupply()
        self.app = Flask(__name__)
        with supply_handler.active_supply_sessions_lock:
            supply_handler.active_supply_sessions[self.SID] = {
                'supply': self.supply, 'channel': 1,
                'limits': {'voltage_max': 32.0, 'current_max': 5.0,
                           'ovp_max': 35.2, 'ocp_max': 5.5},
            }
        self.addCleanup(self._drop_session)
        self.emit = MagicMock()
        self._emit_patch = patch.object(supply_handler, 'emit', self.emit)
        self._emit_patch.start()
        self.addCleanup(self._emit_patch.stop)

    def _drop_session(self):
        with supply_handler.active_supply_sessions_lock:
            supply_handler.active_supply_sessions.pop(self.SID, None)

    def _send(self, data):
        self.emit.reset_mock()
        with self.app.test_request_context('/'):
            from flask import request
            request.sid = self.SID
            self.handle(data)
        self.assertEqual(self.emit.call_count, 1)
        event, payload = self.emit.call_args.args
        self.assertEqual(event, 'supply_command_response')
        return payload

    def test_nan_and_non_numeric_values_are_refused(self):
        for action in ('voltage', 'current', 'ocp', 'ovp'):
            for value in (float('nan'), float('inf'), '5', [1], True):
                reply = self._send({'netname': 'supply1', 'action': action,
                                    'params': {'value': value}})
                self.assertFalse(reply['success'], (action, value))
                self.assertIn("'value' must be a finite number",
                              reply['error'])
        self.assertEqual(self.supply.calls, [])

    def test_non_object_data_and_params_are_refused(self):
        reply = self._send(['supply1', 'voltage'])
        self.assertEqual(reply, {'success': False,
                                 'error': 'Request body must be a JSON object'})
        reply = self._send({'netname': 'supply1', 'action': 'voltage',
                            'params': [3.3]})
        self.assertEqual(reply, {'success': False,
                                 'error': 'params must be a JSON object'})
        self.assertEqual(self.supply.calls, [])

    def test_finite_value_still_set(self):
        reply = self._send({'netname': 'supply1', 'action': 'voltage',
                            'params': {'value': 3.3}})
        self.assertTrue(reply['success'], reply)
        self.assertEqual(self.supply.named('voltage')[0][2]['value'], 3.3)


def _bare(driver_class, **attrs):
    """A driver instance with no VISA session behind it."""
    driver = driver_class.__new__(driver_class)
    for name, value in attrs.items():
        setattr(driver, name, value)
    return driver


class ProtectionOffDriverTest(unittest.TestCase):
    """The real drivers, because reporting "off" here is a safety claim.

    A fake would answer whatever the handler asks; what matters is which
    instruments can actually do it.
    """

    def test_instruments_with_no_way_to_do_it_refuse(self):
        for driver_class in (EA, Keithley2281S):
            driver = _bare(driver_class)
            with self.assertRaisesRegex(SupplyBackendError, 'cannot turn OCP off'):
                driver.disable_ocp(channel=1)
            with self.assertRaisesRegex(SupplyBackendError, 'cannot turn OVP off'):
                driver.disable_ovp(channel=1)

    def test_e36300_refuses_rather_than_silently_doing_nothing(self):
        driver = _bare(KeysightE36000, _model='E36312A')
        driver._write = MagicMock()
        with self.assertRaisesRegex(SupplyBackendError, 'E36312A cannot turn OCP off'):
            driver.disable_ocp(channel=1)
        with self.assertRaisesRegex(SupplyBackendError, 'E36312A cannot turn OVP off'):
            driver.disable_ovp(channel=1)
        driver._write.assert_not_called()

    def test_e36200_writes_the_state_off_for_the_channel(self):
        driver = _bare(KeysightE36000, _model='E36233A')
        driver._write = MagicMock()
        driver._chanlist_to_str = lambda chanlist: str(chanlist)
        driver.disable_ocp(channel=2)
        driver.disable_ovp(channel=2)
        self.assertEqual(
            [c.args[0] for c in driver._write.call_args_list],
            ['SOURce:CURRent:PROTection:STATe OFF, (@2)',
             'SOURce:VOLTage:PROTection:STATe OFF, (@2)'])

    def test_rigol_drivers_write_protection_off(self):
        dp700 = _bare(RigolDP700)
        dp700._write = MagicMock()
        dp700.disable_ocp(channel=1)
        dp700.disable_ovp(channel=1)
        self.assertEqual([c.args[0] for c in dp700._write.call_args_list],
                         [':OUTP:OCP OFF', ':OUTP:OVP OFF'])

        dp800 = _bare(RigolDP800)
        dp800.instr = MagicMock()
        dp800._interpret_channel = lambda channel: 'CH%s' % channel
        dp800.disable_ocp(channel=2)
        dp800.disable_ovp(channel=2)
        self.assertEqual([c.args[0] for c in dp800.instr.write.call_args_list],
                         [':OUTP:OCP CH2,OFF', ':OUTP:OVP CH2,OFF'])


if __name__ == '__main__':
    unittest.main()
