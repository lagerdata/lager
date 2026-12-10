# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The net safety ceiling holds for the driver calls the box's own HTTP
handlers make for the CLI.

``POST /net/command`` (e-load ``cc``/``cv``), ``POST /supply/command``
(``ovp``/``ocp``) and ``POST /battery/command`` (``set_voc``,
``set_volt_full``, ``set_volt_empty``, ``set_current_limit``) all reach the
instrument through a ``Device`` proxy, that is through the hardware
service's ``/invoke``. ``/invoke`` runs ``safety.check_invocation`` on every
call, but the ceiling only applies to driver method names the interlock
lists. These tests run each route end to end: the proxy's HTTP POST is
handed to the real ``/invoke`` view, and a recording driver stands in for
the instrument, so a call the interlock lets through shows up on it.
"""

import json
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _make_module(name):
    mod = types.ModuleType(name)
    mod.__getattr__ = lambda attr: MagicMock()  # type: ignore[method-assign]
    return mod


def _stub(dotted):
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

import lager.hardware_service as hw  # noqa: E402
import lager.safety as safety  # noqa: E402
from flask import Flask  # noqa: E402
from lager.dispatchers import helpers  # noqa: E402
from lager.http_handlers import battery as battery_handler  # noqa: E402
from lager.http_handlers import net_command  # noqa: E402
from lager.http_handlers import supply as supply_handler  # noqa: E402
from lager.nets import device as device_module  # noqa: E402

LIMITS = {'max_voltage': 5.0, 'max_current': 1.0}

RAIL = {
    'name': 'rail', 'role': 'power-supply', 'instrument': 'Rigol_DP832',
    'address': 'USB0::0x1AB1::0x0E11::RAIL::INSTR', 'pin': 1,
    'safety_limits': dict(LIMITS),
}
CELL = {
    'name': 'cell', 'role': 'battery', 'instrument': 'Keithley_2281S',
    'address': 'USB0::0x05E6::0x2281::CELL::INSTR', 'pin': 1,
    'safety_limits': dict(LIMITS),
}
SINK = {
    'name': 'sink', 'role': 'eload', 'instrument': 'Rigol_DL3021',
    'address': 'USB0::0x1AB1::0x0E11::SINK::INSTR',
    'safety_limits': dict(LIMITS),
}
# The same instruments with no ceiling declared: nothing may change for them.
OPEN_RAIL = dict(RAIL, name='open-rail', address='USB0::OPEN::RAIL::INSTR')
OPEN_CELL = dict(CELL, name='open-cell', address='USB0::OPEN::CELL::INSTR')
OPEN_SINK = dict(SINK, name='open-sink', address='USB0::OPEN::SINK::INSTR')
for _record in (OPEN_RAIL, OPEN_CELL, OPEN_SINK):
    del _record['safety_limits']

NETS = [RAIL, CELL, SINK, OPEN_RAIL, OPEN_CELL, OPEN_SINK]


class FakeNetsCache:
    def get_nets(self):
        return list(NETS)

    def find_by_name(self, name):
        return next((r for r in NETS if r.get('name') == name), None)


class RecordingInstrument:
    """Stands in for the cached driver behind /invoke. Every call that the
    interlock lets through lands in ``calls``."""

    def __init__(self):
        self.calls = []

    def get_channel_limits(self, channel=None):
        return {}

    def _safe_query(self, command, default):
        return default

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)

        def method(*args, **kwargs):
            self.calls.append((name, list(args), kwargs))
            return 1.0
        return method

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class InvokeSession:
    """Hands the Device proxy's POST to the real /invoke view."""

    def __init__(self, client):
        self.client = client

    def post(self, url, headers=None, data=None, timeout=None):
        resp = self.client.post('/invoke', data=data, headers=headers)
        return types.SimpleNamespace(
            ok=resp.status_code < 400,
            status_code=resp.status_code,
            content=resp.data,
            json=lambda: json.loads(resp.data),
        )


class HandlerPathTests(unittest.TestCase):

    def setUp(self):
        safety.reset_rate_state()
        self.addCleanup(safety.reset_rate_state)
        cache = FakeNetsCache()
        patches = [
            patch.object(safety, 'get_nets_cache', lambda: cache),
            patch.object(helpers, 'get_nets_cache', lambda: cache),
            patch.object(net_command.Net, 'get_local_nets', staticmethod(lambda: list(NETS))),
            patch.object(device_module, '_session', InvokeSession(hw.app.test_client())),
            patch.dict(hw.device_cache, clear=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.instruments = {}
        for record, module_for in (
                (RAIL, helpers._supply_module_for_instrument),
                (OPEN_RAIL, helpers._supply_module_for_instrument),
                (CELL, helpers._battery_module_for_instrument),
                (OPEN_CELL, helpers._battery_module_for_instrument),
                (SINK, helpers._eload_module_for_instrument),
                (OPEN_SINK, helpers._eload_module_for_instrument)):
            inst = RecordingInstrument()
            hw.device_cache[(module_for(record['instrument']), record['address'])] = inst
            self.instruments[record['name']] = inst

        app = Flask(__name__)
        supply_handler.register_supply_routes(app)
        battery_handler.register_battery_routes(app)
        net_command.register_net_command_routes(app)
        self.client = app.test_client()

    def _supply(self, net, action, value):
        return self.client.post('/supply/command', json={
            'netname': net, 'action': action, 'params': {'value': value}})

    def _battery(self, net, action, value):
        return self.client.post('/battery/command', json={
            'netname': net, 'action': action, 'params': {'value': value}})

    def _eload(self, net, action, value):
        return self.client.post('/net/command', json={
            'netname': net, 'action': action, 'params': {'value': value}})

    def assertRefused(self, resp, net, method, limit_kind):
        body = resp.get_json()
        self.assertFalse(body['success'], body)
        self.assertIn(limit_kind, body['error'])
        self.assertEqual(self.instruments[net].named(method), [])

    # ---- POST /supply/command ovp / ocp ---------------------------------

    def test_supply_ovp_over_the_ceiling_is_refused(self):
        resp = self._supply('rail', 'ovp', 24.0)
        self.assertRefused(resp, 'rail', 'set_overvoltage_protection_value', 'max_voltage')

    def test_supply_ocp_over_the_ceiling_is_refused(self):
        resp = self._supply('rail', 'ocp', 3.0)
        self.assertRefused(resp, 'rail', 'set_overcurrent_protection_value', 'max_current')

    def test_supply_trips_within_the_ceiling_are_set(self):
        self.assertTrue(self._supply('rail', 'ovp', 4.5).get_json()['success'])
        self.assertTrue(self._supply('rail', 'ocp', 0.5).get_json()['success'])
        inst = self.instruments['rail']
        self.assertEqual(inst.named('set_overvoltage_protection_value'),
                         [('set_overvoltage_protection_value', [4.5], {'channel': 1})])
        self.assertEqual(inst.named('set_overcurrent_protection_value'),
                         [('set_overcurrent_protection_value', [0.5], {'channel': 1})])

    # ---- POST /battery/command ------------------------------------------

    def test_battery_voltage_setters_over_the_ceiling_are_refused(self):
        for action in ('set_voc', 'set_volt_full', 'set_volt_empty'):
            with self.subTest(action=action):
                resp = self._battery('cell', action, 24.0)
                self.assertRefused(resp, 'cell', action, 'max_voltage')

    def test_battery_current_limit_over_the_ceiling_is_refused(self):
        resp = self._battery('cell', 'set_current_limit', 3.0)
        self.assertRefused(resp, 'cell', 'set_current_limit', 'max_current')

    def test_battery_setters_within_the_ceiling_are_set(self):
        for action, value in (('set_voc', 4.2), ('set_volt_full', 4.2),
                              ('set_volt_empty', 3.0), ('set_current_limit', 0.5)):
            with self.subTest(action=action):
                self.assertTrue(self._battery('cell', action, value).get_json()['success'])
                self.assertEqual(self.instruments['cell'].named(action),
                                 [(action, [value], {})])

    # ---- POST /net/command e-load ---------------------------------------

    def test_eload_cc_and_cv_over_the_ceiling_are_refused(self):
        for action, kind in (('cc', 'max_current'), ('cv', 'max_voltage')):
            with self.subTest(action=action):
                resp = self._eload('sink', action, 24.0)
                self.assertRefused(resp, 'sink', 'apply_setpoint', kind)

    def test_eload_setpoints_within_the_ceiling_are_set(self):
        self.assertTrue(self._eload('sink', 'cc', 0.5).get_json()['success'])
        self.assertTrue(self._eload('sink', 'cv', 4.5).get_json()['success'])
        self.assertEqual(self.instruments['sink'].named('apply_setpoint'),
                         [('apply_setpoint', ['cc', 0.5], {}),
                          ('apply_setpoint', ['cv', 4.5], {})])

    def test_eload_resistance_and_power_take_no_ceiling(self):
        # A resistance or power setpoint is not a voltage or a current.
        self.assertTrue(self._eload('sink', 'cr', 24.0).get_json()['success'])
        self.assertTrue(self._eload('sink', 'cp', 24.0).get_json()['success'])
        self.assertEqual(len(self.instruments['sink'].named('apply_setpoint')), 2)

    # ---- nets with no ceiling -------------------------------------------

    def test_nets_without_limits_are_unchanged(self):
        self.assertTrue(self._supply('open-rail', 'ovp', 24.0).get_json()['success'])
        self.assertTrue(self._supply('open-rail', 'ocp', 3.0).get_json()['success'])
        for action in ('set_voc', 'set_volt_full', 'set_volt_empty', 'set_current_limit'):
            self.assertTrue(self._battery('open-cell', action, 24.0).get_json()['success'])
        self.assertTrue(self._eload('open-sink', 'cc', 24.0).get_json()['success'])
        self.assertTrue(self._eload('open-sink', 'cv', 24.0).get_json()['success'])
        self.assertEqual(len(self.instruments['open-rail'].named('set_overvoltage_protection_value')), 1)
        for action in ('set_voc', 'set_volt_full', 'set_volt_empty', 'set_current_limit'):
            self.assertEqual(len(self.instruments['open-cell'].named(action)), 1)
        self.assertEqual(len(self.instruments['open-sink'].named('apply_setpoint')), 2)


class KindSetpointCheckTests(unittest.TestCase):
    """safety.check reads apply_setpoint's kind and value in either form."""

    def setUp(self):
        safety.reset_rate_state()
        self.addCleanup(safety.reset_rate_state)
        p = patch.object(safety, 'get_nets_cache', lambda: FakeNetsCache())
        p.start()
        self.addCleanup(p.stop)

    def test_keyword_and_mixed_case_forms_are_checked(self):
        for args, kwargs, kind in (
                ([], {'kind': 'cc', 'value': 9.0}, 'max_current'),
                (['CV'], {'value': 24.0}, 'max_voltage'),
                (['cv', float('nan')], {}, 'max_voltage')):
            with self.subTest(args=args, kwargs=kwargs):
                with self.assertRaises(safety.SafetyViolation) as ctx:
                    safety.check('sink', 'apply_setpoint', args, kwargs)
                self.assertEqual(ctx.exception.limit_kind, kind)

    def test_other_kinds_are_not_rate_limited(self):
        with patch.dict(os.environ, {'LAGER_SAFETY_RATE_MAX': '2'}):
            for _ in range(5):
                safety.check('sink', 'apply_setpoint', ['cr', 100.0], {})
            safety.check('sink', 'apply_setpoint', ['cc', 0.5], {})
            safety.check('sink', 'apply_setpoint', ['cc', 0.5], {})
            with self.assertRaises(safety.RateLimitExceeded):
                safety.check('sink', 'apply_setpoint', ['cc', 0.5], {})


if __name__ == '__main__':
    unittest.main()
