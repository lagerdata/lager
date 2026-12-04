# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for a gpio net's declared power-up level.

``PUT /nets/<name>/power-up`` records the level (merging, like
``/safety-limits``); ``POST /nets/power-up`` checks or writes each LabJack's
boot config from the declared nets, one hardware_service call per LabJack,
locked on the same device identity as ``/invoke``. The whole-record
``PUT /nets/<name>`` validates the field too, so no save path stores a level
the apply cannot honor.
"""

import json
import os
import sys
import tempfile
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

from flask import Flask  # noqa: E402
from lager.cache import get_nets_cache  # noqa: E402
from lager.http_handlers import nets_handler  # noqa: E402
from lager.nets import net as net_module  # noqa: E402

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


class SetPowerUpTests(_Fixture):
    def test_sets_the_level_and_leaves_every_other_field_alone(self):
        before = self.record('PUMP')
        res = self.client.put('/nets/PUMP/power-up', json={"power_up": "LOW"})
        self.assertEqual(res.status_code, 200)
        after = self.record('PUMP')
        self.assertEqual(after['power_up'], 'low')
        self.assertEqual({k: v for k, v in after.items() if k != 'power_up'}, before)

    def test_null_clears_it(self):
        self.client.put('/nets/PUMP/power-up', json={"power_up": "high"})
        res = self.client.put('/nets/PUMP/power-up', json={"power_up": None})
        self.assertEqual(res.status_code, 200)
        self.assertNotIn('power_up', self.record('PUMP'))

    def test_refuses_non_gpio_nets_and_instruments_with_no_backend(self):
        for name in ('AIN', 'AAR'):
            res = self.client.put(f'/nets/{name}/power-up', json={"power_up": "low"})
            self.assertEqual(res.status_code, 400, name)
            self.assertNotIn('power_up', self.record(name))

    def test_an_ftdi_adbus_net_can_declare_a_level(self):
        res = self.client.put('/nets/FT/power-up', json={"power_up": "low"})
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(self.record('FT')['power_up'], 'low')

    def test_an_ftdi_acbus_net_is_refused(self):
        res = self.client.put('/nets/FT_AC/power-up', json={"power_up": "low"})
        self.assertEqual(res.status_code, 400)
        self.assertIn('AD0-AD7', res.get_json()['error'])

    def test_an_ftdi_channel_shared_with_an_i2c_net_is_refused(self):
        res = self.client.put('/nets/Q_A/power-up', json={"power_up": "low"})
        self.assertEqual(res.status_code, 400)
        self.assertIn('Q_I2C', res.get_json()['error'])
        # The same pin on the part's other channel is free.
        res = self.client.put('/nets/Q_B/power-up', json={"power_up": "low"})
        self.assertEqual(res.status_code, 200, res.get_json())

    def test_refuses_a_level_that_is_not_low_or_high(self):
        for value in ("input", "on", 0, ""):
            res = self.client.put('/nets/PUMP/power-up', json={"power_up": value})
            self.assertEqual(res.status_code, 400, value)

    def test_missing_key_and_unknown_net(self):
        self.assertEqual(self.client.put('/nets/PUMP/power-up', json={}).status_code, 400)
        self.assertEqual(
            self.client.put('/nets/NOPE/power-up', json={"power_up": "low"}).status_code, 404)

    def test_whole_record_put_validates_the_field(self):
        rec = dict(self.record('AAR'), power_up='low')
        self.assertEqual(self.client.put('/nets/AAR', json=rec).status_code, 400)
        rec = dict(self.record('FT_AC'), power_up='low')
        self.assertEqual(self.client.put('/nets/FT_AC', json=rec).status_code, 400)
        rec = dict(self.record('PUMP'), power_up='High')
        self.assertEqual(self.client.put('/nets/PUMP', json=rec).status_code, 200)
        self.assertEqual(self.record('PUMP')['power_up'], 'high')


class WholeRecordFtdiAcbusTests(_Fixture):
    """``PUT /nets/<name>`` refuses an FTDI gpio net on an ACBUS pin.

    The driver refuses AC0-AC7 at construction, so without a save-time
    check a record written straight to the box saved and failed at use.
    """

    def _put(self, name, **fields):
        rec = {"name": name, "role": "gpio", "instrument": "FTDI_FT232H",
               "address": "USB0::0x0403::0x6014::FT1::INSTR"}
        rec.update(fields)
        return self.client.put(f'/nets/{name}', json=rec)

    def _names(self):
        with open(self.path, encoding='utf-8') as f:
            return [n.get('name') for n in json.load(f)]

    def test_acbus_pins_are_refused_with_the_driver_message(self):
        from lager.io.gpio.ft232h_gpio import FT232HGPIO
        for pin in ("AC2", "ac2", 10, "10"):
            res = self._put('NEW_AC', pin=pin)
            self.assertEqual(res.status_code, 400, pin)
            err = res.get_json()['error']
            self.assertIn('AC2 (bit 10)', err)
            self.assertIn('AD0-AD7', err)
            # The same text the driver raises at use.
            with self.assertRaises(Exception) as ctx:
                FT232HGPIO('NEW_AC', pin)
            self.assertIn(err, str(ctx.exception))
        self.assertNotIn('NEW_AC', self._names())

    def test_ft2232h_acbus_is_refused_too(self):
        res = self._put('NEW_AC', pin="AC0", instrument="FTDI_FT2232H",
                        address="USB0::0x0403::0x6010::FT2::INSTR")
        self.assertEqual(res.status_code, 400)
        self.assertNotIn('NEW_AC', self._names())

    def test_adbus_pins_and_other_roles_still_save(self):
        for pin in (4, "7", "AD5"):
            res = self._put('NEW_AD', pin=pin)
            self.assertEqual(res.status_code, 200, (pin, res.get_json()))
        # Not a gpio net, or not an FTDI one: not this check's call.
        res = self._put('NEW_SPI', role="spi", pin=10)
        self.assertEqual(res.status_code, 200, res.get_json())
        res = self.client.put('/nets/NEW_T7', json={
            "name": "NEW_T7", "role": "gpio", "instrument": "LabJack_T7",
            "address": T7, "pin": 10})
        self.assertEqual(res.status_code, 200, res.get_json())
        # An unparseable pin is the driver's error to give at use.
        res = self._put('NEW_BAD', pin="ZZ9")
        self.assertEqual(res.status_code, 200, res.get_json())


class ApplyTests(_Fixture):
    def _post(self, body, run):
        calls = []

        class FakeDevice:
            def __init__(self, name, net_info, timeout=None):
                self.name, self.net_info = name, net_info

            def run(self, **kw):
                calls.append((self.name, self.net_info, kw))
                return run(self.net_info, kw)

        with patch('lager.nets.device.Device', FakeDevice):
            res = self.client.post('/nets/power-up', json=body)
        return res, calls

    def test_one_call_per_labjack_with_only_its_declared_nets(self):
        self.client.put('/nets/PUMP/power-up', json={"power_up": "low"})
        self.client.put('/nets/BLOW/power-up', json={"power_up": "low"})
        self.client.put('/nets/VALVE/power-up', json={"power_up": "low"})
        res, calls = self._post({"mode": "plan"},
                                lambda info, kw: {"model": "X", "in_sync": True, "pins": []})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(calls), 2)
        by_device = {c[1]['device_id']: sorted(n['name'] for n in c[2]['nets']) for c in calls}
        self.assertIn(['BLOW', 'PUMP'], by_device.values())
        self.assertIn(['VALVE'], by_device.values())
        for name, info, kw in calls:
            self.assertEqual(name, 'power_up_hs')
            self.assertEqual(kw['mode'], 'plan')
        data = res.get_json()
        # Every gpio net a backend could hold a level for; never the Aardvark.
        self.assertEqual(data['undeclared'], ['FT', 'FT_AC', 'Q_A', 'Q_B', 'SENSE'])
        self.assertTrue(data['in_sync'])

    def test_an_ftdi_part_gets_its_own_call_named_ftdi(self):
        self.client.put('/nets/PUMP/power-up', json={"power_up": "low"})
        self.client.put('/nets/FT/power-up', json={"power_up": "high"})
        res, calls = self._post({"mode": "plan"},
                                lambda info, kw: {"in_sync": True, "pins": []})
        by_device = {c[1]['device_id']: [n['name'] for n in c[2]['nets']] for c in calls}
        self.assertEqual(by_device['ft232h:FT1'], ['FT'])
        backends = {d['device_id']: d['backend'] for d in res.get_json()['devices']}
        self.assertEqual(backends['ft232h:FT1'], 'ftdi')
        labjack = [b for k, b in backends.items() if k.startswith('labjack')]
        self.assertEqual(labjack, ['labjack'])

    def test_the_lock_identity_matches_invoke(self):
        from lager.http_handlers.net_command import _physical_device_id
        self.client.put('/nets/PUMP/power-up', json={"power_up": "low"})
        _, calls = self._post({"mode": "plan"},
                              lambda info, kw: {"in_sync": True, "pins": []})
        self.assertEqual(calls[0][1]['device_id'],
                         _physical_device_id('gpio', 'LabJack_T7', self.record('PUMP')))

    def test_a_device_error_is_reported_per_device(self):
        from lager.nets.device import DeviceError
        self.client.put('/nets/PUMP/power-up', json={"power_up": "low"})

        def boom(info, kw):
            raise DeviceError({"error": "pins FIO0 are outputs"})
        res, _ = self._post({"mode": "apply"}, boom)
        data = res.get_json()
        self.assertEqual(data['devices'][0]['error'], 'pins FIO0 are outputs')
        # A failed entry still names its family, so the CLI can title it.
        self.assertEqual(data['devices'][0]['backend'], 'labjack')
        self.assertFalse(data['in_sync'])

    def test_apply_passes_allow_undeclared(self):
        self.client.put('/nets/PUMP/power-up', json={"power_up": "low"})
        _, calls = self._post({"mode": "apply", "allow_undeclared": True},
                              lambda info, kw: {"in_sync": True, "pins": []})
        self.assertEqual(calls[0][2]['mode'], 'apply')
        self.assertTrue(calls[0][2]['allow_undeclared'])

    def test_unknown_mode_is_400(self):
        res = self.client.post('/nets/power-up', json={"mode": "write"})
        self.assertEqual(res.status_code, 400)

    def test_nothing_declared_reports_no_devices(self):
        res, calls = self._post({}, lambda info, kw: {})
        self.assertEqual(calls, [])
        self.assertEqual(res.get_json()['devices'], [])


if __name__ == '__main__':
    unittest.main()
