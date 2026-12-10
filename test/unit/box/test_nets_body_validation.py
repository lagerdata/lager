# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Request-body validation on ``PUT /nets/<name>`` and ``POST /nets/power-up``.

A body that is valid JSON but not an object (a list, a string, a number)
reached ``data.get(...)`` and raised AttributeError, answered as a 500. A
``name`` that is not a string was saved as-is; a list there is unhashable and
made every later saved-net lookup raise TypeError while building the cache's
name index. Each is a client error and must be a 400 that writes nothing.
"""

import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock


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
    'bleak', 'picoscope', 'brainstem',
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

from flask import Flask
from lager.cache import get_nets_cache
from lager.http_handlers import nets_handler
from lager.nets import net as net_module

T7 = "USB0::0x0CD5::0x0007::470000001::INSTR"
U3 = "USB0::0x0CD5::0x0003::320000001::INSTR"
FT4 = "USB0::0x0403::0x6011::FT4::INSTR"


def _saved_nets():
    return [
        {"name": "PUMP", "role": "gpio", "instrument": "LabJack_T7", "address": T7, "pin": "FIO3"},
        {"name": "BLOW", "role": "gpio", "instrument": "LabJack_T7", "address": T7, "pin": "FIO2"},
        {"name": "SENSE", "role": "gpio", "instrument": "LabJack_T7", "address": T7, "pin": "FIO0"},
        {"name": "VALVE", "role": "gpio", "instrument": "LabJack_U3", "address": U3, "pin": "EIO2"},
        {"name": "AIN", "role": "adc", "instrument": "LabJack_T7", "address": T7, "pin": 0},
        {"name": "FT", "role": "gpio", "instrument": "FTDI_FT232H",
         "address": "USB0::0x0403::0x6014::FT1::INSTR", "pin": 4},
        {"name": "FT_AC", "role": "gpio", "instrument": "FTDI_FT232H",
         "address": "USB0::0x0403::0x6014::FT1::INSTR", "pin": "AC2"},
        # An FT4232H with an i2c net on channel A and gpio nets on A and B.
        {"name": "Q_A", "role": "gpio", "instrument": "FTDI_FT4232H",
         "address": FT4, "pin": 3, "params": {"interface": "A"}},
        {"name": "Q_B", "role": "gpio", "instrument": "FTDI_FT4232H",
         "address": FT4, "pin": 3, "params": {"interface": "B"}},
        {"name": "Q_I2C", "role": "i2c", "instrument": "FTDI_FT4232H",
         "address": FT4, "params": {"interface": "A"}},
        # An instrument with no power-up backend.
        {"name": "AAR", "role": "gpio", "instrument": "Aardvark",
         "address": "2237000001", "pin": 1},
    ]


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'saved_nets.json')
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump(_saved_nets(), f)
        self._orig_write_path = net_module.LOCAL_NETS_PATH
        net_module.LOCAL_NETS_PATH = self.path
        self.cache = get_nets_cache()
        self._orig_cache_path = self.cache._path
        self.cache._path = self.path
        self.cache.invalidate()
        app = Flask(__name__)
        nets_handler.register_nets_routes(app)
        self.client = app.test_client()

    def tearDown(self):
        net_module.LOCAL_NETS_PATH = self._orig_write_path
        self.cache._path = self._orig_cache_path
        self.cache.invalidate()
        self.tmp.cleanup()

    def record(self, name):
        with open(self.path, encoding='utf-8') as f:
            return next(n for n in json.load(f) if n.get('name') == name)


class NetsPutBodyTests(_Fixture):
    def _put(self, body):
        return self.client.put('/nets/PUMP', data=json.dumps(body),
                               content_type='application/json')

    def test_non_object_bodies_are_400(self):
        for body in (["PUMP", "gpio"], "PUMP", 7, True):
            res = self._put(body)
            self.assertEqual(res.status_code, 400, (body, res.get_data()))
            self.assertIn('error', res.get_json())

    def test_non_string_name_role_or_instrument_is_400_and_saves_nothing(self):
        with open(self.path, encoding='utf-8') as f:
            before = f.read()
        base = {"name": "PUMP", "role": "gpio", "instrument": "LabJack_T7",
                "address": T7, "pin": "FIO3"}
        for key in ('name', 'role', 'instrument'):
            res = self._put({**base, key: ["PUMP"]})
            self.assertEqual(res.status_code, 400, (key, res.get_data()))
        with open(self.path, encoding='utf-8') as f:
            self.assertEqual(f.read(), before)
        self.cache.invalidate()
        self.assertIsNotNone(self.cache.find_by_name("PUMP"))

    def test_a_valid_record_still_saves(self):
        res = self._put({"name": "PUMP", "role": "gpio", "instrument": "LabJack_T7",
                         "address": T7, "pin": "FIO4"})
        self.assertEqual(res.status_code, 200, res.get_data())
        self.assertEqual(self.record("PUMP")["pin"], "FIO4")


class PowerUpPostBodyTests(_Fixture):
    def test_non_object_bodies_are_400(self):
        for body in (["apply"], "apply", 1):
            res = self.client.post('/nets/power-up', data=json.dumps(body),
                                   content_type='application/json')
            self.assertEqual(res.status_code, 400, (body, res.get_data()))
            self.assertIn('error', res.get_json())

    def test_falsy_non_object_bodies_are_400_not_a_plan(self):
        # `get_json(...) or {}` read these as an empty object and ran the plan.
        for body in ([], "", 0, False):
            res = self.client.post('/nets/power-up', data=json.dumps(body),
                                   content_type='application/json')
            self.assertEqual(res.status_code, 400, (body, res.get_data()))
            self.assertIn('error', res.get_json())

    def test_an_empty_body_still_means_an_empty_object(self):
        res = self.client.post('/nets/power-up', data=b'',
                               content_type='application/json')
        self.assertNotEqual(res.status_code, 400, res.get_data())


if __name__ == '__main__':
    unittest.main()
