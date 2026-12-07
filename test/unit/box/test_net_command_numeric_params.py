# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Numeric parameters of POST /net/command for the dac, gpio, arm and watt-meter
roles (box/lager/http_handlers/net_command.py).

These were read with a bare ``float()`` or ``int()``: "nan" reached the
instrument, a list or object was a 500, and a negative watt-meter duration or
gpio poll interval reached the device. Each is now a 400 before the device
call.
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
    {"name": "dac1", "role": "dac", "instrument": "LabJack_T7", "address": "T7"},
    {"name": "gpio1", "role": "gpio", "instrument": "LabJack_T7", "address": "T7"},
    {"name": "arm1", "role": "arm", "instrument": "Dexarm", "address": "/dev/ttyACM0"},
    {"name": "watt1", "role": "watt-meter", "instrument": "Joulescope_JS220",
     "address": "JS220"},
]

BAD_NUMBERS = ['nan', 'inf', [1], {'v': 1}, 'abc']


class TestNumericParams(unittest.TestCase):

    def setUp(self):
        app = Flask(__name__)
        net_command.register_net_command_routes(app)
        self.client = app.test_client()

    def _run(self, netname, action, params):
        dev = MagicMock()
        dev.wait_for_level.return_value = 0.5
        dev.move.return_value = [1, 2, 3]
        dev.move_by.return_value = [1, 2, 3]
        dev.measure.return_value = {"value": 1.0}
        body = {'netname': netname, 'action': action, 'params': params}
        with patch('lager.http_handlers.net_command.Net') as NetMock, \
                patch('lager.http_handlers.net_command.Device',
                      return_value=dev):
            NetMock.get_local_nets.return_value = SAVED_NETS
            resp = self.client.post('/net/command', json=body)
        return resp, dev

    def _refused(self, netname, action, params, method):
        resp, dev = self._run(netname, action, params)
        self.assertEqual(resp.status_code, 400, resp.get_json())
        getattr(dev, method).assert_not_called()

    def test_dac_set_value(self):
        for value in BAD_NUMBERS:
            with self.subTest(value=value):
                self._refused('dac1', 'set', {'value': value}, 'output')
        resp, dev = self._run('dac1', 'set', {'value': '1.25'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        dev.output.assert_called_once_with(1.25)

    def test_gpio_wait_for_level_tuning(self):
        cases = [('timeout', v) for v in BAD_NUMBERS + [-1]]
        cases += [('poll_interval', v) for v in BAD_NUMBERS + [-0.5]]
        cases += [(k, v) for k in ('scan_rate', 'scans_per_read')
                  for v in BAD_NUMBERS + [0, -3, 2.5]]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                self._refused('gpio1', 'wait_for_level',
                              {'level': 1, key: value}, 'wait_for_level')
        resp, dev = self._run('gpio1', 'wait_for_level',
                              {'level': 1, 'timeout': 0, 'poll_interval': 0.01,
                               'scan_rate': 1000, 'scans_per_read': '10'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        dev.wait_for_level.assert_called_once_with(
            1, timeout=0.0, poll_interval=0.01, scan_rate=1000, scans_per_read=10)

    def test_arm_move_coordinates(self):
        for value in BAD_NUMBERS:
            with self.subTest(action='move', value=value):
                self._refused('arm1', 'move', {'x': value, 'y': 0, 'z': 0}, 'move')
            with self.subTest(action='move_by', value=value):
                self._refused('arm1', 'move_by', {'dx': value}, 'move_by')
        resp, dev = self._run('arm1', 'move_by', {'dy': 5})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(dev.move_by.call_args[0], (0.0, 5.0, 0.0))

    def test_watt_duration_must_be_positive(self):
        for value in BAD_NUMBERS + [-1]:
            with self.subTest(value=value):
                self._refused('watt1', 'read', {'duration': value}, 'measure')


if __name__ == '__main__':
    unittest.main()
