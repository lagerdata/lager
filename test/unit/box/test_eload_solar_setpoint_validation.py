# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Setpoint validation for the ``eload`` and ``solar`` roles of POST /net/command
(box/lager/http_handlers/net_command.py).

``float()`` accepts "nan", and NaN compares false against every bound, so a
NaN setpoint used to pass the handler's range checks and reach the
instrument. A list or object raised TypeError, which the route answered with
a 500. Both are now refused with 400 before the device proxy is built.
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
from lager.http_handlers import net_command  # noqa: E402

SAVED_NETS = [
    {"name": "load1", "role": "eload", "instrument": "Rigol_DL3021",
     "address": "USB0::0x1AB1::0x0E11::DL3A000000001::INSTR"},
    {"name": "pv1", "role": "solar", "instrument": "EA_PSB_10060",
     "address": "USB0::0x232C::0x0000::0000000001::INSTR"},
]

BAD_VALUES = ['nan', 'NaN', 'inf', '-inf', [1], {'v': 1}]


class TestSetpointValidation(unittest.TestCase):

    def setUp(self):
        app = Flask(__name__)
        net_command.register_net_command_routes(app)
        self.client = app.test_client()

    def _run(self, netname, action, params):
        dev = MagicMock()
        dev.apply_setpoint.return_value = 1.0
        dev.read_setpoint.return_value = 1.0
        dev.irradiance.return_value = '1000 W/m^2'
        dev.resistance.return_value = '1.0 Ohm'
        body = {'netname': netname, 'action': action, 'params': params}
        with patch('lager.http_handlers.net_command.Net') as NetMock, \
                patch('lager.http_handlers.net_command.Device',
                      return_value=dev):
            NetMock.get_local_nets.return_value = SAVED_NETS
            resp = self.client.post('/net/command', json=body)
        return resp, dev

    def test_eload_setpoint_must_be_finite_number(self):
        for action in ('cc', 'cv', 'cr', 'cp'):
            for value in BAD_VALUES:
                with self.subTest(action=action, value=value):
                    resp, dev = self._run('load1', action, {'value': value})
                    self.assertEqual(resp.status_code, 400, resp.get_json())
                    self.assertIn('value', resp.get_json()['error'])
                    dev.apply_setpoint.assert_not_called()

    def test_eload_valid_setpoint_still_applied(self):
        resp, dev = self._run('load1', 'cc', {'value': '0.5'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        dev.apply_setpoint.assert_called_once_with('cc', 0.5)

    def test_eload_read_without_value(self):
        resp, dev = self._run('load1', 'cv', {})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        dev.read_setpoint.assert_called_once_with('cv')
        dev.apply_setpoint.assert_not_called()

    def test_solar_setpoint_must_be_finite_number(self):
        for action in ('irradiance', 'resistance'):
            for value in BAD_VALUES:
                with self.subTest(action=action, value=value):
                    resp, dev = self._run('pv1', action, {'value': value})
                    self.assertEqual(resp.status_code, 400, resp.get_json())
                    self.assertIn('value', resp.get_json()['error'])
                    dev.irradiance.assert_not_called()
                    dev.resistance.assert_not_called()

    def test_solar_range_checks_kept(self):
        resp, dev = self._run('pv1', 'irradiance', {'value': 2000})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Irradiance too high', resp.get_json()['error'])
        resp, dev = self._run('pv1', 'resistance', {'value': 0})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Resistance must be positive', resp.get_json()['error'])

    def test_solar_valid_setpoint_still_applied(self):
        resp, dev = self._run('pv1', 'irradiance', {'value': '800'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        dev.irradiance.assert_called_once_with(800.0)


if __name__ == '__main__':
    unittest.main()
