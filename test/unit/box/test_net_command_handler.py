# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the generic POST /net/command handler
(box/lager/http_handlers/net_command.py).

The box package has hardware-only dependencies (pyvisa, usb, labjack, …) that
only exist inside the Docker container. We stub them in sys.modules before
import so these tests run on any developer machine, then drive the Flask route
through its test client.

Every Tier-1 role now routes through hardware_service via a Device proxy
(POST :8080/invoke), the same single-owner path supply/battery use, so these
tests mock ``net_command.Device`` and assert the handler calls the right proxy
method and shapes the response. Config persistence for spi/i2c stays box-side,
so those tests also patch the dispatcher module.

Covered:
  - each Tier-1 role dispatches to the right Device method and shapes the response
  - role is resolved from saved_nets.json; unknown net → 404
  - unsupported role → 501; unknown/!allowed action → 400; missing value → 400
  - hardware errors (DeviceError) → 502
"""

import json
import os
import sys
import types
import unittest
from urllib.parse import parse_qs, urlsplit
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
    # http_handlers/__init__ imports .uart, which needs flask_socketio.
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
    {"name": "gpi1", "role": "gpio", "instrument": "labjack_t7"},
    {"name": "adc1", "role": "adc", "instrument": "labjack_t7"},
    {"name": "dac1", "role": "dac", "instrument": "labjack_t7"},
    {"name": "tc1", "role": "thermocouple", "instrument": "phidget"},
    {"name": "watt1", "role": "watt-meter", "instrument": "joulescope"},
    {"name": "load1", "role": "eload", "instrument": "rigol_dl3021",
     "address": "USB0::0x1AB1::0x0E11::DL3A::INSTR"},
    {"name": "solar1", "role": "solar", "instrument": "EA_PSB_10080_60",
     "address": "USB0::0x232E::0x0032::EA123::INSTR"},
    {"name": "spi1", "role": "spi", "instrument": "labjack_t7"},
    {"name": "i2c1", "role": "i2c", "instrument": "labjack_t7"},
    {"name": "energy1", "role": "energy-analyzer", "instrument": "joulescope"},
    {"name": "arm1", "role": "arm", "instrument": "dexarm",
     "location": {"serial_number": "ARM123"}},
    {"name": "cam1", "role": "webcam", "pin": "video0"},
    {"name": "camnodev", "role": "webcam"},
    {"name": "router1", "role": "router", "address": "192.168.88.1"},
    # A scope and one of its channels. `scope` is the instrument, which is
    # what carries the timebase and the trigger; `scope-channel` is a
    # channel of it, and per-channel commands go there.
    {"name": "pico1", "role": "scope", "instrument": "picoscope_2000"},
    {"name": "scope1", "role": "scope-channel", "instrument": "picoscope_2000",
     "pin": 1},
    # A role /net/command has no handler for, keeping the 501 path covered.
    # Batteries are driven by their own endpoint, not this one. Scope used to
    # serve this purpose and no longer can, now that it has a handler.
    {"name": "batt1", "role": "battery", "instrument": "keithley_2281s"},
]


def _make_client():
    app = Flask(__name__)
    net_command.register_net_command_routes(app)
    return app.test_client()


class TestNetCommandHandler(unittest.TestCase):

    def setUp(self):
        self.client = _make_client()

    def _post(self, body):
        return self.client.post('/net/command', json=body)

    def _run(self, body, dev=None, nets=None):
        """POST with net_command.Net and net_command.Device both mocked.

        Returns (response, dev) so callers can assert on the Device proxy calls.
        """
        dev = MagicMock() if dev is None else dev
        with patch('lager.http_handlers.net_command.Net') as NetMock, \
                patch('lager.http_handlers.net_command.Device',
                      return_value=dev) as DeviceMock:
            NetMock.get_local_nets.return_value = nets or SAVED_NETS
            resp = self._post(body)
        self._DeviceMock = DeviceMock
        return resp, dev

    def _patch_dispatcher(self, dotted, **attrs):
        """Build a fake dispatcher module and patch it into sys.modules."""
        fake = types.ModuleType(dotted)
        for name, value in attrs.items():
            setattr(fake, name, value)
        return patch.dict(sys.modules, {dotted: fake}), fake

    # ----- gpio -----

    def test_gpio_input(self):
        dev = MagicMock()
        dev.input.return_value = 1
        r, dev = self._run({"netname": "gpi1", "action": "input"}, dev)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["value"], 1)
        self.assertIn("HIGH", data["message"])
        dev.input.assert_called_once_with()

    def test_gpio_wait_for_level(self):
        dev = MagicMock()
        dev.wait_for_level.return_value = 0.25
        r, dev = self._run(
            {"netname": "gpi1", "action": "wait_for_level",
             "params": {"level": 1, "timeout": 5, "scan_rate": 1000}}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertAlmostEqual(data["value"], 0.25, places=4)
        dev.wait_for_level.assert_called_once_with(1, timeout=5.0, scan_rate=1000)

    def test_gpio_wait_for_level_timeout_is_502(self):
        # A device-side timeout surfaces from hardware_service as a DeviceError.
        dev = MagicMock()
        dev.wait_for_level.side_effect = net_command.DeviceError("no edge")
        r, _ = self._run(
            {"netname": "gpi1", "action": "wait_for_level",
             "params": {"level": 1, "timeout": 1}}, dev)
        self.assertEqual(r.status_code, 502)

    def test_a_not_ready_answer_has_no_hardware_error_prefix(self):
        """#682: hardware_service marks a driver's "still opening" sentence
        not-ready. It reaches the user as it is, at the same status."""
        message = ('opening the oscilloscope (25 s so far); a PicoScope '
                   'that was just plugged in can take about a minute')
        dev = MagicMock()
        dev.input.side_effect = net_command.DeviceError(
            {'error': message, 'error_type': 'not-ready'})
        r, _ = self._run({"netname": "gpi1", "action": "input"}, dev)
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.get_json()["error"], message)

    def test_any_other_device_error_keeps_the_hardware_error_prefix(self):
        dev = MagicMock()
        dev.input.side_effect = net_command.DeviceError(
            {'error': 'Function call failed: no edge'})
        r, _ = self._run({"netname": "gpi1", "action": "input"}, dev)
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.get_json()["error"],
                         "Hardware error: Function call failed: no edge")

    def test_gpio_output_toggle(self):
        # Toggle is resolved inside the gpio_hs adapter; the handler passes the
        # raw level through and reports the resulting level the adapter returns.
        dev = MagicMock()
        dev.output.return_value = 1
        r, dev = self._run({"netname": "gpi1", "action": "output",
                            "params": {"level": "toggle"}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], 1)
        dev.output.assert_called_once_with("toggle")

    def test_gpio_output_high_level(self):
        dev = MagicMock()
        dev.output.return_value = 1
        r, dev = self._run({"netname": "gpi1", "action": "output",
                            "params": {"level": "high"}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], 1)
        dev.output.assert_called_once_with("high")

    def test_gpio_output_high(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "gpi1", "action": "output_high"}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])
        dev.output.assert_called_once_with(1)

    # ----- adc / dac -----

    def test_adc_read(self):
        dev = MagicMock()
        dev.input.return_value = 1.234567
        r, dev = self._run({"netname": "adc1", "action": "read"}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertAlmostEqual(data["value"], 1.234567, places=5)
        self.assertIn("V", data["message"])

    def test_dac_set(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "dac1", "action": "set",
                            "params": {"value": 1.5}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])
        dev.output.assert_called_once_with(1.5)

    def test_dac_set_missing_value_is_400(self):
        r, _ = self._run({"netname": "dac1", "action": "set"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["success"])

    # ----- thermocouple -----

    def test_thermocouple_read(self):
        dev = MagicMock()
        dev.read.return_value = 25.5
        r, dev = self._run({"netname": "tc1", "action": "read"}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], 25.5)
        dev.read.assert_called_once_with()

    # ----- watt-meter -----

    def test_watt_meter_read(self):
        dev = MagicMock()
        dev.measure.return_value = {"value": 0.5}
        r, dev = self._run({"netname": "watt1", "action": "read"}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], 0.5)
        dev.measure.assert_called_once_with("read", 0.1)

    def test_watt_meter_current(self):
        dev = MagicMock()
        dev.measure.return_value = {"value": 0.0123}
        r, dev = self._run({"netname": "watt1", "action": "current",
                            "params": {"duration": 0.5}}, dev)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertAlmostEqual(data["value"], 0.0123, places=5)
        self.assertIn("A", data["message"])
        dev.measure.assert_called_once_with("current", 0.5)

    def test_watt_meter_all(self):
        dev = MagicMock()
        dev.measure.return_value = {"current": 0.1, "voltage": 3.3, "power": 0.33}
        r, dev = self._run({"netname": "watt1", "action": "all",
                            "params": {"duration": 1.0}}, dev)
        self.assertEqual(r.status_code, 200)
        value = r.get_json()["value"]
        self.assertAlmostEqual(value["current"], 0.1, places=5)
        self.assertAlmostEqual(value["voltage"], 3.3, places=3)
        self.assertAlmostEqual(value["power"], 0.33, places=3)
        dev.measure.assert_called_once_with("all", 1.0)

    def test_measurement_duration_not_a_number_is_400(self):
        # float() raises TypeError for a list, which the route answered with
        # a 500, and accepts "nan", which reached the instrument as the
        # integration window (and the proxy timeout).
        for netname, action in (("watt1", "read"), ("energy1", "read_stats")):
            for bad in ([1], {"s": 1}, "nan", "inf"):
                with self.subTest(net=netname, duration=bad):
                    r, dev = self._run({"netname": netname, "action": action,
                                        "params": {"duration": bad}})
                    self.assertEqual(r.status_code, 400)
                    self.assertIn("duration", r.get_json()["error"])
                    dev.measure.assert_not_called()

    # ----- eload -----

    def test_eload_state(self):
        dev = MagicMock()
        dev.get_state_dict.return_value = {
            "mode": "CC", "input_enabled": True,
            "measured_voltage": 3.30, "measured_current": 0.50,
            "measured_power": 1.65, "current_setting": 0.5,
        }
        r, dev = self._run({"netname": "load1", "action": "state"}, dev)
        self.assertEqual(r.status_code, 200)
        value = r.get_json()["value"]
        self.assertEqual(value["mode"], "CC")
        self.assertTrue(value["input_enabled"])
        self.assertAlmostEqual(value["current_setting"], 0.5, places=3)
        dev.get_state_dict.assert_called_once_with()
        # Routed to the right hardware_service module + VISA address.
        device_name, net_info = self._DeviceMock.call_args.args
        self.assertEqual(device_name, "rigol_dl3021")
        self.assertEqual(net_info["address"], "USB0::0x1AB1::0x0E11::DL3A::INSTR")

    def test_eload_cc_set(self):
        dev = MagicMock()
        dev.apply_setpoint.return_value = 0.5
        r, dev = self._run({"netname": "load1", "action": "cc",
                            "params": {"value": 0.5}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])
        dev.apply_setpoint.assert_called_once_with("cc", 0.5)

    def test_eload_cc_read(self):
        dev = MagicMock()
        dev.read_setpoint.return_value = 0.5
        r, dev = self._run({"netname": "load1", "action": "cc"}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])
        dev.read_setpoint.assert_called_once_with("cc")

    def test_eload_enable_switches_the_input_on(self):
        r, dev = self._run({"netname": "load1", "action": "enable"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])
        dev.enable.assert_called_once_with()
        dev.disable.assert_not_called()

    def test_eload_disable_switches_the_input_off(self):
        r, dev = self._run({"netname": "load1", "action": "disable"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])
        dev.disable.assert_called_once_with()
        dev.enable.assert_not_called()

    def test_eload_gwinstek_pel3000_routes_to_its_module(self):
        nets = [{"name": "load1", "role": "eload", "instrument": "GWInstek_PEL3000",
                 "address": "USB0::0x2184::0x000D::GES160052::INSTR", "pin": "1"}]
        dev = MagicMock()
        dev.apply_setpoint.return_value = 0.1
        r, dev = self._run({"netname": "load1", "action": "cc",
                            "params": {"value": 0.1}}, dev, nets=nets)
        self.assertEqual(r.status_code, 200)
        dev.apply_setpoint.assert_called_once_with("cc", 0.1)
        device_name, net_info = self._DeviceMock.call_args.args
        self.assertEqual(device_name, "gwinstek_pel3000")
        self.assertEqual(net_info["address"], "USB0::0x2184::0x000D::GES160052::INSTR")

    _PEL_NETS = [{"name": "load1", "role": "eload", "instrument": "GWInstek_PEL3000",
                  "address": "USB0::0x2184::0x000D::GES160052::INSTR", "pin": "1"}]

    def test_eload_range_set(self):
        dev = MagicMock(device_name="gwinstek_pel3000")
        dev.apply_current_range.return_value = {"current_range": "Low", "current_setting": 0.1}
        r, dev = self._run({"netname": "load1", "action": "range",
                            "params": {"value": "LOW"}}, dev, nets=self._PEL_NETS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], {"current_range": "Low", "current_setting": 0.1})
        dev.apply_current_range.assert_called_once_with("LOW")
        dev.read_current_range.assert_not_called()

    def test_eload_range_read(self):
        dev = MagicMock(device_name="gwinstek_pel3000")
        dev.read_current_range.return_value = {"current_range": "High", "current_setting": 1.2}
        r, dev = self._run({"netname": "load1", "action": "range", "params": {}},
                           dev, nets=self._PEL_NETS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"]["current_range"], "High")
        dev.apply_current_range.assert_not_called()

    def test_eload_range_on_a_load_without_it_is_error(self):
        dev = MagicMock(device_name="rigol_dl3021")
        r, dev = self._run({"netname": "load1", "action": "range",
                            "params": {"value": "LOW"}}, dev, nets=self._PEL_NETS)
        self.assertEqual(r.status_code, 502)
        self.assertIn("does not support setting the current range", r.get_json()["error"])
        dev.apply_current_range.assert_not_called()

    def test_eload_von_set_with_latch(self):
        dev = MagicMock(device_name="gwinstek_pel3000")
        dev.apply_von.return_value = {"von": 2.5, "von_latch": False}
        r, dev = self._run({"netname": "load1", "action": "von",
                            "params": {"value": 2.5, "latch": False}}, dev, nets=self._PEL_NETS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], {"von": 2.5, "von_latch": False})
        dev.apply_von.assert_called_once_with(2.5, False)

    def test_eload_von_read(self):
        dev = MagicMock(device_name="gwinstek_pel3000")
        dev.read_von.return_value = {"von": 0.0, "von_latch": True}
        r, dev = self._run({"netname": "load1", "action": "von", "params": {}},
                           dev, nets=self._PEL_NETS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["message"], "Von 0.0 V, latch on")
        dev.apply_von.assert_not_called()

    def test_eload_von_latch_only(self):
        dev = MagicMock(device_name="gwinstek_pel3000")
        dev.apply_von.return_value = {"von": 2.5, "von_latch": True}
        self._run({"netname": "load1", "action": "von", "params": {"latch": True}},
                  dev, nets=self._PEL_NETS)
        dev.apply_von.assert_called_once_with(None, True)

    def test_eload_von_on_a_load_without_it_is_error(self):
        dev = MagicMock(device_name="rigol_dl3021")
        r, dev = self._run({"netname": "load1", "action": "von",
                            "params": {"value": 2.5}}, dev, nets=self._PEL_NETS)
        self.assertEqual(r.status_code, 502)
        self.assertIn("does not support setting Von", r.get_json()["error"])
        dev.apply_von.assert_not_called()

    def test_eload_unsupported_instrument_is_error(self):
        nets = [{"name": "load1", "role": "eload",
                 "instrument": "acme_9000", "address": "USB::x"}]
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = nets
            r = self._post({"netname": "load1", "action": "cc",
                            "params": {"value": 0.5}})
        # ELoadBackendError (LagerBackendError) -> 502 by the dispatch loop.
        self.assertEqual(r.status_code, 502)
        self.assertFalse(r.get_json()["success"])

    # ----- solar -----

    def test_solar_set(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "solar1", "action": "set"}, dev)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["success"])
        self.assertIn("initialized and started in PV simulation mode",
                      data["message"])
        dev.set_mode.assert_called_once_with()
        # Routed to the role-unique solar_hs adapter (NOT lager.power.supply.ea)
        # keyed on the same VISA address a supply net on this EA would use.
        device_name, net_info = self._DeviceMock.call_args.args
        self.assertEqual(device_name, "solar_hs")
        self.assertEqual(net_info["address"], "USB0::0x232E::0x0032::EA123::INSTR")
        # Mode init gets a widened proxy budget.
        self.assertEqual(self._DeviceMock.call_args.kwargs.get("timeout"), 90.0)

    def test_solar_stop(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "solar1", "action": "stop"}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertIn("stopped", r.get_json()["message"])
        dev.stop_mode.assert_called_once_with()

    def test_solar_irradiance_read(self):
        dev = MagicMock()
        dev.irradiance.return_value = "1000.0"
        r, dev = self._run({"netname": "solar1", "action": "irradiance"}, dev)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["message"], "1000.0")
        self.assertAlmostEqual(data["value"], 1000.0, places=3)
        dev.irradiance.assert_called_once_with(None)

    def test_solar_irradiance_set(self):
        dev = MagicMock()
        dev.irradiance.return_value = "800.0"
        r, dev = self._run({"netname": "solar1", "action": "irradiance",
                            "params": {"value": 800}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertAlmostEqual(r.get_json()["value"], 800.0, places=3)
        dev.irradiance.assert_called_once_with(800.0)

    def test_solar_irradiance_out_of_range_is_400(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "solar1", "action": "irradiance",
                            "params": {"value": 2000}}, dev)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["success"])
        dev.irradiance.assert_not_called()

    def test_solar_mpp_reads_parse_numeric_value(self):
        dev = MagicMock()
        dev.mpp_current.return_value = "1.234 A"
        r, dev = self._run({"netname": "solar1", "action": "mpp_current"}, dev)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["message"], "1.234 A")
        self.assertAlmostEqual(data["value"], 1.234, places=3)

    def test_solar_resistance_set(self):
        dev = MagicMock()
        dev.resistance.return_value = "2.50"
        r, dev = self._run({"netname": "solar1", "action": "resistance",
                            "params": {"value": 2.5}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertAlmostEqual(r.get_json()["value"], 2.5, places=3)
        dev.resistance.assert_called_once_with(2.5)

    def test_solar_resistance_nonpositive_is_400(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "solar1", "action": "resistance",
                            "params": {"value": 0}}, dev)
        self.assertEqual(r.status_code, 400)
        dev.resistance.assert_not_called()

    def test_solar_unparseable_read_passes_string_through(self):
        dev = MagicMock()
        dev.resistance.return_value = "n/a"
        r, dev = self._run({"netname": "solar1", "action": "resistance"}, dev)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["message"], "n/a")
        self.assertEqual(data["value"], "n/a")

    def test_solar_unknown_action_is_400(self):
        r, _ = self._run({"netname": "solar1", "action": "sunset"})
        self.assertEqual(r.status_code, 400)

    def test_solar_unsupported_instrument_is_error(self):
        nets = [{"name": "solar1", "role": "solar",
                 "instrument": "acme_pv", "address": "USB::x"}]
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = nets
            r = self._post({"netname": "solar1", "action": "voc"})
        # SolarBackendError (LagerBackendError) -> 502 by the dispatch loop.
        self.assertEqual(r.status_code, 502)
        self.assertFalse(r.get_json()["success"])

    # ----- spi -----

    def test_spi_transfer_pads_to_n_words(self):
        # Padding to n_words happens inside the spi_hs adapter; the handler
        # forwards the raw data + n_words and formats the returned words.
        dev = MagicMock()
        dev.transfer.return_value = {"words": [0xDE, 0xAD, 0xBE, 0xEF],
                                     "word_size": 8}
        r, dev = self._run({"netname": "spi1", "action": "transfer",
                            "params": {"data": [1, 2], "n_words": 4}}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"], [0xDE, 0xAD, 0xBE, 0xEF])
        self.assertEqual(data["message"], "DE AD BE EF")
        self.assertEqual(data["word_size"], 8)
        dev.transfer.assert_called_once_with([1, 2], 4, 0xFF, False, None)

    def test_spi_read(self):
        dev = MagicMock()
        dev.read.return_value = {"words": [1, 2, 3], "word_size": 8}
        r, dev = self._run({"netname": "spi1", "action": "read",
                            "params": {"n_words": 3}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], [1, 2, 3])
        dev.read.assert_called_once_with(3, 0xFF, False, None)

    def test_spi_write_full_duplex(self):
        dev = MagicMock()
        dev.read_write.return_value = {"words": [0x11, 0x22], "word_size": 8}
        r, dev = self._run({"netname": "spi1", "action": "write",
                            "params": {"data": [0x11, 0x22]}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], [0x11, 0x22])
        dev.read_write.assert_called_once_with([0x11, 0x22], False, None)

    def test_spi_config_persists_and_returns_effective(self):
        helpers = MagicMock()
        helpers.find_saved_net.return_value = {"name": "spi1", "params": {}}
        effective = {"mode": 0, "bit_order": "msb", "frequency_hz": 2_000_000,
                     "word_size": 8, "cs_active": "low", "cs_mode": "auto"}
        ctx, fake = self._patch_dispatcher(
            'lager.protocols.spi.dispatcher',
            _persist_params=MagicMock(),
            _get_spi_params=MagicMock(return_value=effective),
            helpers=helpers,
            SPIBackendError=type('SPIBackendError', (Exception,), {}))
        dev = MagicMock()
        with ctx:
            r, dev = self._run({"netname": "spi1", "action": "config",
                                "params": {"frequency_hz": 2_000_000}}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"]["frequency_hz"], 2_000_000)
        dev.config.assert_called_once_with({"frequency_hz": 2_000_000})
        fake._persist_params.assert_called_once_with("spi1", frequency_hz=2_000_000)

    def test_spi_config_carries_a_box_side_warning_to_the_cli(self):
        """#515 item 1: a clamp used to reach a container log and stop there.

        The adapter hands it back across /invoke, the handler puts it in the
        response, and the CLI prints it. An older CLI reads message, value and
        error only, so the new key is ignored rather than fatal.
        """
        helpers = MagicMock()
        helpers.find_saved_net.return_value = {"name": "spi1", "params": {}}
        effective = {"mode": 0, "bit_order": "msb", "frequency_hz": 2_000_000,
                     "word_size": 8, "cs_active": "low", "cs_mode": "auto"}
        ctx, fake = self._patch_dispatcher(
            'lager.protocols.spi.dispatcher',
            _persist_params=MagicMock(),
            _get_spi_params=MagicMock(return_value=effective),
            helpers=helpers,
            SPIBackendError=type('SPIBackendError', (Exception,), {}))
        dev = MagicMock()
        dev.config.return_value = {"warnings": ["clock clamped to 71400 Hz"]}
        with ctx:
            r, dev = self._run({"netname": "spi1", "action": "config",
                                "params": {"frequency_hz": 2_000_000}}, dev)
        self.assertEqual(r.get_json()["warnings"],
                         ["clock clamped to 71400 Hz"])

    def test_a_config_with_nothing_to_warn_about_sends_no_warnings_key(self):
        helpers = MagicMock()
        helpers.find_saved_net.return_value = {"name": "spi1", "params": {}}
        effective = {"mode": 0, "bit_order": "msb", "frequency_hz": 2_000_000,
                     "word_size": 8, "cs_active": "low", "cs_mode": "auto"}
        ctx, fake = self._patch_dispatcher(
            'lager.protocols.spi.dispatcher',
            _persist_params=MagicMock(),
            _get_spi_params=MagicMock(return_value=effective),
            helpers=helpers,
            SPIBackendError=type('SPIBackendError', (Exception,), {}))
        dev = MagicMock()
        dev.config.return_value = {"warnings": []}
        with ctx:
            r, dev = self._run({"netname": "spi1", "action": "config",
                                "params": {"frequency_hz": 2_000_000}}, dev)
        self.assertNotIn("warnings", r.get_json())

    def test_an_unconfigured_net_names_no_request(self):
        """#515 item 2: the default was being reported as a user's request.

        `_get_spi_params` fills in 1 MHz for a net that stored no frequency.
        A U3 cannot reach it, so the message read "(requested 1000000Hz)" for
        a request nobody had made.
        """
        helpers = MagicMock()
        helpers.find_saved_net.return_value = {"name": "spi1", "params": {}}
        effective = {"mode": 0, "bit_order": "msb", "frequency_hz": 1_000_000,
                     "word_size": 8, "cs_active": "low", "cs_mode": "auto"}
        ctx, fake = self._patch_dispatcher(
            'lager.protocols.spi.dispatcher',
            _persist_params=MagicMock(),
            _get_spi_params=MagicMock(return_value=effective),
            achieved_frequency_hz=MagicMock(return_value=71_400),
            helpers=helpers,
            SPIBackendError=type('SPIBackendError', (Exception,), {}))
        with ctx:
            r, _ = self._run({"netname": "spi1", "action": "config",
                              "params": {}}, MagicMock())
        self.assertNotIn("requested", r.get_json()["message"])
        self.assertIn("freq=71400Hz", r.get_json()["message"])

    def test_a_real_request_is_still_named(self):
        """The clause earns its place when the user did ask for something."""
        helpers = MagicMock()
        helpers.find_saved_net.return_value = {
            "name": "spi1", "params": {"frequency_hz": 2_000_000}}
        effective = {"mode": 0, "bit_order": "msb", "frequency_hz": 2_000_000,
                     "word_size": 8, "cs_active": "low", "cs_mode": "auto"}
        ctx, fake = self._patch_dispatcher(
            'lager.protocols.spi.dispatcher',
            _persist_params=MagicMock(),
            _get_spi_params=MagicMock(return_value=effective),
            achieved_frequency_hz=MagicMock(return_value=71_400),
            helpers=helpers,
            SPIBackendError=type('SPIBackendError', (Exception,), {}))
        with ctx:
            r, _ = self._run({"netname": "spi1", "action": "config",
                              "params": {"frequency_hz": 2_000_000}},
                             MagicMock())
        self.assertIn("(requested 2000000Hz)", r.get_json()["message"])

    def test_spi_config_rejects_bad_frequency(self):
        r, _ = self._run({"netname": "spi1", "action": "config",
                          "params": {"frequency_hz": 0}})
        self.assertEqual(r.status_code, 400)

    def test_spi_known_role_unknown_action_is_400_not_501(self):
        # The control plane treats 501 as "use the /python fallback"; a supported
        # role with an unsupported action must be a 400, never a 501.
        r, _ = self._run({"netname": "spi1", "action": "bogus"})
        self.assertEqual(r.status_code, 400)

    def test_spi_hardware_error_is_502(self):
        dev = MagicMock()
        dev.read.side_effect = net_command.DeviceError("bus fault")
        r, _ = self._run({"netname": "spi1", "action": "read",
                          "params": {"n_words": 2}}, dev)
        self.assertEqual(r.status_code, 502)

    # ----- i2c -----

    def test_i2c_scan_with_devices(self):
        dev = MagicMock()
        dev.scan.return_value = [0x48, 0x50]
        r, dev = self._run({"netname": "i2c1", "action": "scan"}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"], [0x48, 0x50])
        self.assertIn("Found 2 device(s)", data["message"])
        self.assertIn("0x48", data["message"])
        dev.scan.assert_called_once_with(None, None, None)

    def test_i2c_scan_empty(self):
        dev = MagicMock()
        dev.scan.return_value = []
        r, dev = self._run({"netname": "i2c1", "action": "scan"}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"], [])
        self.assertEqual(data["message"], "No devices found")

    def test_i2c_read(self):
        dev = MagicMock()
        dev.read.return_value = [0xAB, 0xCD]
        r, dev = self._run({"netname": "i2c1", "action": "read",
                            "params": {"address": 0x48, "num_bytes": 2}}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"], [0xAB, 0xCD])
        self.assertEqual(data["message"], "AB CD")
        dev.read.assert_called_once_with(0x48, 2, None)

    def test_i2c_write(self):
        dev = MagicMock()
        r, dev = self._run({"netname": "i2c1", "action": "write",
                            "params": {"address": 0x50, "data": [1, 2, 3]}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Wrote 3 byte(s) to 0x50", r.get_json()["message"])
        dev.write.assert_called_once_with(0x50, [1, 2, 3], None)

    def test_i2c_transfer(self):
        dev = MagicMock()
        dev.write_read.return_value = [0x99]
        r, dev = self._run({"netname": "i2c1", "action": "transfer",
                            "params": {"address": 0x48, "data": [7],
                                       "num_bytes": 1}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], [0x99])
        dev.write_read.assert_called_once_with(0x48, [7], 1, None)

    def test_i2c_config_persists_and_returns_effective(self):
        helpers = MagicMock()
        helpers.find_saved_net.return_value = {
            "name": "i2c1", "params": {"frequency_hz": 100_000}}
        ctx, fake = self._patch_dispatcher(
            'lager.protocols.i2c.dispatcher',
            _persist_params=MagicMock(),
            helpers=helpers,
            I2CBackendError=type('I2CBackendError', (Exception,), {}))
        dev = MagicMock()
        with ctx:
            r, dev = self._run({"netname": "i2c1", "action": "config",
                                "params": {"frequency_hz": 400_000,
                                           "pull_ups": True}}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"]["frequency_hz"], 400_000)
        self.assertTrue(data["value"]["pull_ups"])
        dev.config.assert_called_once_with(400_000, True)
        fake._persist_params.assert_called_once_with(
            "i2c1", frequency_hz=400_000, pull_ups=True)

    def test_i2c_scan_with_range(self):
        dev = MagicMock()
        dev.scan.return_value = [0x10]
        r, dev = self._run({"netname": "i2c1", "action": "scan",
                            "params": {"start_addr": 0x08, "end_addr": 0x20}}, dev)
        self.assertEqual(r.status_code, 200)
        dev.scan.assert_called_once_with(0x08, 0x20, None)

    def test_i2c_read_missing_param_is_400(self):
        r, _ = self._run({"netname": "i2c1", "action": "read",
                          "params": {"address": 0x48}})
        self.assertEqual(r.status_code, 400)

    # ----- energy-analyzer -----

    def test_energy_read_stats(self):
        dev = MagicMock()
        dev.measure.return_value = {
            "current": {"mean": 0.001234},
            "voltage": {"mean": 3.3},
            "power": {"mean": 0.004072},
        }
        r, dev = self._run({"netname": "energy1", "action": "read_stats",
                            "params": {"duration": 2.0}}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertIn("I 0.001234 A", data["message"])
        self.assertIn("V 3.300 V", data["message"])
        dev.measure.assert_called_once_with("read_stats", 2.0)

    def test_energy_read_energy_long_duration_not_over_clamped(self):
        # Direct :9000 callers may integrate up to 120s (the old :5000 CLI
        # budget); the 30s clamp belongs only to Stout's Nginx-proxied path.
        dev = MagicMock()
        dev.measure.return_value = {
            "energy_j": 1.5, "charge_c": 0.5, "duration_s": 99.0}
        r, dev = self._run({"netname": "energy1", "action": "read_energy",
                            "params": {"duration": 99}}, dev)
        self.assertEqual(r.status_code, 200)
        dev.measure.assert_called_once_with("read_energy", 99.0)

    def test_energy_read_energy_clamps_max_duration(self):
        dev = MagicMock()
        dev.measure.return_value = {
            "energy_j": 1.5, "charge_c": 0.5, "duration_s": 120.0}
        r, dev = self._run({"netname": "energy1", "action": "read_energy",
                            "params": {"duration": 999}}, dev)
        self.assertEqual(r.status_code, 200)
        # 999s exceeds the 120s cap -> clamped to 120.0
        dev.measure.assert_called_once_with("read_energy", 120.0)

    def test_energy_read_stats_clamps_min_duration(self):
        dev = MagicMock()
        dev.measure.return_value = {}
        r, dev = self._run({"netname": "energy1", "action": "read_stats",
                            "params": {"duration": 0.001}}, dev)
        self.assertEqual(r.status_code, 200)
        # 0.001s is below the 0.1s floor -> clamped to 0.1
        dev.measure.assert_called_once_with("read_stats", 0.1)

    def test_energy_unknown_action_is_400(self):
        r, _ = self._run({"netname": "energy1", "action": "bogus"})
        self.assertEqual(r.status_code, 400)

    # ----- arm -----

    def test_arm_position(self):
        dev = MagicMock()
        dev.position.return_value = [0.0, 300.0, 0.0]
        r, dev = self._run({"netname": "arm1", "action": "position"}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"], [0.0, 300.0, 0.0])
        self.assertIn("X: 0.0 Y: 300.0 Z: 0.0", data["message"])
        dev.position.assert_called_once_with()
        # Routed through the arm_hs adapter with the serial-keyed device lock.
        device_name, net_info = self._DeviceMock.call_args.args
        self.assertEqual(device_name, "arm_hs")
        self.assertEqual(net_info["device_id"], "dexarm:ARM123")
        # Wide enough for the driver's own bounded M114 attempts to report first.
        self.assertEqual(self._DeviceMock.call_args.kwargs["timeout"], 20.0)

    def test_arm_move_passes_coords_and_timeout(self):
        dev = MagicMock()
        dev.move.return_value = [50.0, 250.0, -20.0]
        r, dev = self._run({"netname": "arm1", "action": "move",
                            "params": {"x": 50, "y": 250, "z": -20}}, dev)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], [50.0, 250.0, -20.0])
        dev.move.assert_called_once_with(50.0, 250.0, -20.0, timeout=15.0)
        # Proxy timeout is widened past the box-side move timeout.
        self.assertEqual(self._DeviceMock.call_args.kwargs["timeout"], 30.0)

    def test_arm_move_missing_coord_is_400(self):
        r, _ = self._run({"netname": "arm1", "action": "move",
                          "params": {"x": 50, "y": 250}})
        self.assertEqual(r.status_code, 400)

    def test_arm_move_by_defaults_missing_deltas_to_zero(self):
        dev = MagicMock()
        dev.move_by.return_value = [50.0, 240.0, 0.0]
        r, dev = self._run({"netname": "arm1", "action": "move_by",
                            "params": {"dy": -10}}, dev)
        self.assertEqual(r.status_code, 200)
        dev.move_by.assert_called_once_with(0.0, -10.0, 0.0, timeout=15.0)

    def test_arm_move_timeout_over_cap_is_400_before_any_device_call(self):
        # A wait past arm_hs.MAX_MOVE_TIMEOUT_S outlives hardware_service's
        # 30 s call deadline, which restarts the service. Refused up front.
        dev = MagicMock()
        r, dev = self._run({"netname": "arm1", "action": "move",
                            "params": {"x": 0, "y": 300, "z": 0,
                                       "timeout": 30}}, dev)
        self.assertEqual(r.status_code, 400)
        self.assertIn("at most 25", r.get_json()["error"])
        self._DeviceMock.assert_not_called()
        dev.move.assert_not_called()

    def test_arm_move_by_negative_timeout_is_400(self):
        r, _ = self._run({"netname": "arm1", "action": "move_by",
                          "params": {"dz": 5, "timeout": -1}})
        self.assertEqual(r.status_code, 400)
        self._DeviceMock.assert_not_called()

    def test_arm_move_zero_timeout_is_400_not_the_default(self):
        # 0 used to fall through `or 15.0` and run a 15 s move.
        for action, params in (("move", {"x": 0, "y": 300, "z": 0}),
                               ("move_by", {"dz": 5})):
            dev = MagicMock()
            r, dev = self._run({"netname": "arm1", "action": action,
                                "params": dict(params, timeout=0)}, dev)
            self.assertEqual(r.status_code, 400, action)
            self.assertIn("greater than 0", r.get_json()["error"])
            dev.move.assert_not_called()
            dev.move_by.assert_not_called()

    def test_arm_move_timeout_at_cap_is_accepted(self):
        dev = MagicMock()
        dev.move.return_value = [0.0, 300.0, 0.0]
        r, dev = self._run({"netname": "arm1", "action": "move",
                            "params": {"x": 0, "y": 300, "z": 0,
                                       "timeout": 25}}, dev)
        self.assertEqual(r.status_code, 200)
        dev.move.assert_called_once_with(0.0, 300.0, 0.0, timeout=25.0)
        self.assertEqual(self._DeviceMock.call_args.kwargs["timeout"], 40.0)

    def test_arm_home_and_motors(self):
        for action, method in (("go_home", "go_home"),
                               ("enable_motor", "enable_motor"),
                               ("disable_motor", "disable_motor")):
            dev = MagicMock()
            r, dev = self._run({"netname": "arm1", "action": action}, dev)
            self.assertEqual(r.status_code, 200, action)
            self.assertTrue(r.get_json()["success"], action)
            getattr(dev, method).assert_called_once_with()

    def test_arm_read_and_save_position(self):
        dev = MagicMock()
        dev.read_and_save_position.return_value = [1.0, 2.0, 3.0]
        r, dev = self._run({"netname": "arm1",
                            "action": "read_and_save_position"}, dev)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"], [1.0, 2.0, 3.0])
        self.assertIn("Saved position", data["message"])

    def test_arm_set_acceleration_without_retract_keeps_the_arms_value(self):
        # An omitted retract used to be sent as 60, which silently replaced
        # V2.4.x's default of 40.
        dev = MagicMock()
        dev.set_acceleration.return_value = [30.0, 25.0, 40.0]
        r, dev = self._run({"netname": "arm1", "action": "set_acceleration",
                            "params": {"acceleration": 30,
                                       "travel_acceleration": 25}}, dev)
        self.assertEqual(r.status_code, 200)
        dev.set_acceleration.assert_called_once_with(
            30, 25, retract_acceleration=None)

    def test_arm_set_acceleration_reports_the_readback(self):
        dev = MagicMock()
        dev.set_acceleration.return_value = [30.0, 25.0, 41.0]
        r, dev = self._run({"netname": "arm1", "action": "set_acceleration",
                            "params": {"acceleration": 30,
                                       "travel_acceleration": 25,
                                       "retract_acceleration": 41}}, dev)
        self.assertEqual(r.status_code, 200)
        dev.set_acceleration.assert_called_once_with(
            30, 25, retract_acceleration=41)
        body = r.get_json()
        self.assertIn("print=30 travel=25 retract=41", body["message"])
        self.assertEqual(body["value"], {"acceleration": 30.0,
                                         "travel_acceleration": 25.0,
                                         "retract_acceleration": 41.0})

    def test_arm_set_acceleration_not_applied_is_502(self):
        dev = MagicMock()
        dev.set_acceleration.side_effect = net_command.DeviceError(
            "The arm reports acceleration print=60 travel=60 retract=40 after "
            "print=30 travel=25 retract=41 was written.")
        r, _ = self._run({"netname": "arm1", "action": "set_acceleration",
                          "params": {"acceleration": 30,
                                     "travel_acceleration": 25,
                                     "retract_acceleration": 41}}, dev)
        self.assertEqual(r.status_code, 502)

    def test_arm_get_acceleration(self):
        dev = MagicMock()
        dev.get_acceleration.return_value = [60.0, 60.0, 40.0]
        r, dev = self._run({"netname": "arm1", "action": "get_acceleration"}, dev)
        self.assertEqual(r.status_code, 200)
        dev.get_acceleration.assert_called_once_with()
        body = r.get_json()
        self.assertIn("print=60 travel=60 retract=40", body["message"])
        self.assertEqual(body["value"]["retract_acceleration"], 40.0)

    def test_arm_set_acceleration_missing_param_is_400(self):
        r, _ = self._run({"netname": "arm1", "action": "set_acceleration",
                          "params": {"acceleration": 30}})
        self.assertEqual(r.status_code, 400)

    def test_arm_out_of_bounds_is_502(self):
        # arm_hs enforces workspace bounds inside hardware_service and the
        # proxy surfaces that as a DeviceError.
        dev = MagicMock()
        dev.move.side_effect = net_command.DeviceError(
            "Target position out of Dexarm workspace bounds")
        r, _ = self._run({"netname": "arm1", "action": "move",
                          "params": {"x": 9999, "y": 0, "z": 0}}, dev)
        self.assertEqual(r.status_code, 502)

    def test_arm_unknown_action_is_400(self):
        r, _ = self._run({"netname": "arm1", "action": "bogus"})
        self.assertEqual(r.status_code, 400)

    # ----- webcam -----

    def _run_webcam(self, body, **svc_attrs):
        """POST with Net mocked and a fake lager.automation.webcam module.

        The handler does `from lager.automation import webcam`, which resolves
        through the parent package attribute when the real submodule was
        already imported — so patch both sys.modules and the attribute.
        """
        import lager.automation as automation_pkg

        from lager.automation.webcam import controls

        fake = types.ModuleType('lager.automation.webcam')
        # Where the real module says a stream's port is reached on a Linux Box.
        fake.stream_host = lambda: "127.0.0.1"
        # The handler checks snapshot options with the real module.
        fake.controls = controls
        for name, value in svc_attrs.items():
            setattr(fake, name, value)
        with patch.dict(sys.modules, {'lager.automation.webcam': fake}), \
                patch.object(automation_pkg, 'webcam', fake, create=True), \
                patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            resp = self._post(body)
        return resp, fake

    def test_webcam_start(self):
        start_stream = MagicMock(return_value={
            "url": "http://localhost:8090/stream.mjpg", "port": 8090})
        r, fake = self._run_webcam(
            {"netname": "cam1", "action": "start"}, start_stream=start_stream)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["value"]["port"], 8090)
        self.assertFalse(data["value"]["already_running"])
        self.assertIn("Stream started", data["message"])
        # Video device is normalized to /dev/...; box_ip comes from the
        # request host when not supplied. A client that predates the origin
        # fields is recorded as the CLI with no attributed user.
        fake.start_stream.assert_called_once_with(
            "cam1", "/dev/video0", "localhost", source="cli", started_by=None)

    def test_webcam_start_records_origin(self):
        start_stream = MagicMock(return_value={
            "url": "http://localhost:8090/", "port": 8090})
        r, fake = self._run_webcam(
            {"netname": "cam1", "action": "start",
             "params": {"source": "api", "started_by": "alice"}},
            start_stream=start_stream)
        self.assertEqual(r.status_code, 200)
        fake.start_stream.assert_called_once_with(
            "cam1", "/dev/video0", "localhost", source="api", started_by="alice")

    def test_webcam_status_includes_origin(self):
        info = MagicMock(return_value={
            "url": "http://localhost:8090/", "port": 8090,
            "video_device": "/dev/video0", "source": "cli",
            "started_by": "alice"})
        r, _ = self._run_webcam(
            {"netname": "cam1", "action": "status"}, get_stream_info=info)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["value"]["running"])
        self.assertEqual(data["value"]["source"], "cli")
        self.assertEqual(data["value"]["started_by"], "alice")

    def test_webcam_snapshot_returns_frame_inline(self):
        info = MagicMock(return_value={
            "url": "http://localhost:8090/", "port": 8090,
            "video_device": "/dev/video0"})
        resp = MagicMock(status_code=200, content=b"\xff\xd8jpeg-bytes")
        with patch('requests.get', return_value=resp) as get:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot"}, get_stream_info=info)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        # Loopback to the streamer: the stream port need not be reachable
        # from wherever the caller sits.
        get.assert_called_once_with(
            "http://127.0.0.1:8090/snapshot/cam1", timeout=8)
        import base64
        self.assertEqual(base64.b64decode(data["value"]["jpeg_base64"]),
                         b"\xff\xd8jpeg-bytes")
        self.assertEqual(data["value"]["bytes"], len(b"\xff\xd8jpeg-bytes"))

    def test_webcam_snapshot_without_stream_is_device_error(self):
        with patch('requests.get') as get:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot"},
                get_stream_info=MagicMock(return_value=None))
        self.assertGreaterEqual(r.status_code, 400)
        self.assertIn("start it first", r.get_json().get("error", ""))
        get.assert_not_called()

    def test_webcam_snapshot_streamer_failure_is_device_error(self):
        info = MagicMock(return_value={
            "url": "http://localhost:8090/", "port": 8090,
            "video_device": "/dev/video0"})
        resp = MagicMock(status_code=503, content=b"No frame available")
        with patch('requests.get', return_value=resp):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot"}, get_stream_info=info)
        self.assertGreaterEqual(r.status_code, 400)
        self.assertIn("503", r.get_json().get("error", ""))

    _CAM_INFO = {"url": "http://localhost:8090/", "port": 8090,
                 "video_device": "/dev/video0"}

    def _streamer(self, status=200, data=None):
        """A stand-in for requests.request to a streamer's JSON API."""
        resp = MagicMock(status_code=status)
        resp.json.return_value = data if data is not None else {}
        return patch('requests.request', return_value=resp)

    def test_webcam_view_reads_the_streams_view(self):
        view = {"zoom": 2.0, "x": 0.4, "y": 0.6, "rotate": 0}
        with self._streamer(data=view) as request:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "view", "params": {"box_ip": "10.0.0.5"}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"], view)
        # box_ip is the address for URLs, never a view field: with nothing
        # else given this is a read.
        request.assert_called_once_with(
            "GET", "http://127.0.0.1:8090/api/view", json=None, timeout=8)

    def test_webcam_view_sends_every_field_in_one_request(self):
        answer = {"success": True, "zoom": 4.0, "x": 0.59, "y": 0.41, "clamped": ["zoom"],
                  "seq": 41}
        with self._streamer(data=answer) as request:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "view",
                 "params": {"box_ip": "10.0.0.5", "zoom": 9, "x": 0.59, "y": 0.41}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        request.assert_called_once_with(
            "POST", "http://127.0.0.1:8090/api/view/set",
            json={"zoom": 9, "x": 0.59, "y": 0.41}, timeout=8)
        self.assertEqual(data["value"], {"zoom": 4.0, "x": 0.59, "y": 0.41, "clamped": ["zoom"]})
        self.assertIn("clamped: zoom", data["message"])

    def test_webcam_view_the_stream_refuses_is_400_with_its_reason(self):
        with self._streamer(status=400, data={"success": False,
                                              "error": "rotate must be 0, 90, 180 or 270"}):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "view", "params": {"rotate": 45}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["error"], "rotate must be 0, 90, 180 or 270")

    def test_webcam_view_on_a_stream_from_an_older_box_says_to_restart_it(self):
        with self._streamer(status=404):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "view", "params": {"zoom": 2}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 502)
        self.assertIn("stop it and start it again", r.get_json()["error"])

    def test_webcam_view_failure_carries_the_streamers_reason(self):
        with self._streamer(status=500, data={"success": False,
                                              "error": "The view could not be saved."}):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "view", "params": {"zoom": 2}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 502)
        self.assertIn("The view could not be saved.", r.get_json()["error"])

    def test_webcam_raw_snapshot_from_an_older_stream_is_not_refused(self):
        # ``raw`` is older than the other options: every streamer has it.
        resp = MagicMock(status_code=200, content=b"\xff\xd8raw", headers={})
        with patch('requests.get', return_value=resp):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot", "params": {"raw": True}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 200)

    def test_webcam_view_without_stream_is_device_error(self):
        with self._streamer() as request:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "view", "params": {"zoom": 2}},
                get_stream_info=MagicMock(return_value=None))
        self.assertIn("start it first", r.get_json().get("error", ""))
        request.assert_not_called()

    def test_webcam_status_detail_adds_what_the_streamer_reports(self):
        answers = {
            "http://127.0.0.1:8090/api/view": {
                "zoom": 4.0, "x": 0.59, "y": 0.41, "rotate": 0, "flip_h": False,
                "flip_v": False, "region": {"x1": 0.465, "y1": 0.285, "x2": 0.715, "y2": 0.535},
                "width": 640, "height": 480, "seq": 99},
            "http://127.0.0.1:8090/api/info": {
                "model": "Doc Cam", "fps": 29.8, "frame_age": 0.02, "mode_error": None,
                "capturing": True,
                "mode": {"width": 640, "height": 480, "fps": 30}, "net": "cam1"},
            "http://127.0.0.1:8090/api/modes": {
                "modes": [{"width": 1920, "height": 1080, "fps": [30]}]},
        }

        def request(method, url, json=None, timeout=None):
            resp = MagicMock(status_code=200)
            resp.json.return_value = answers[url]
            return resp

        with patch('requests.request', side_effect=request):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "status", "params": {"detail": True}},
                get_stream_info=MagicMock(return_value=dict(self._CAM_INFO, source="cli")))
        stream = r.get_json()["value"]["stream"]
        self.assertEqual(stream["zoom"], 4.0)
        self.assertEqual(stream["region"]["x2"], 0.715)
        self.assertEqual((stream["fps"], stream["frame_age"], stream["model"]),
                         (29.8, 0.02, "Doc Cam"))
        self.assertIs(stream["capturing"], True)
        self.assertEqual(stream["modes"], [{"width": 1920, "height": 1080, "fps": [30]}])
        # The only larger mode is 16:9 and the stream is 4:3: no still of
        # the stream's shape is larger than the stream.
        self.assertIsNone(stream["full_res"])
        # The streamer's own bookkeeping is not passed on.
        self.assertNotIn("seq", stream)
        self.assertNotIn("net", stream)

    def test_webcam_status_detail_of_an_older_stream_is_none(self):
        with self._streamer(status=404):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "status", "params": {"detail": True}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        value = r.get_json()["value"]
        self.assertTrue(value["running"])
        self.assertIsNone(value["stream"])

    def test_webcam_status_without_detail_asks_the_streamer_nothing(self):
        with self._streamer() as request:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "status"},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertNotIn("stream", r.get_json()["value"])
        request.assert_not_called()

    def test_webcam_snapshot_options_go_to_the_streamer_and_the_frame_comes_back(self):
        frame = {"width": 816, "height": 612, "seq": None,
                 "region": {"x1": 0.465, "y1": 0.285, "x2": 0.715, "y2": 0.535}}
        resp = MagicMock(status_code=200, content=b"\xff\xd8still",
                         headers={"X-Lager-Frame": json.dumps(frame)})
        with patch('requests.get', return_value=resp) as get:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot",
                 "params": {"center": [0.59, 0.41], "zoom": 4, "full_res": True,
                            "max_size": 1600, "grid": True, "fresh": True}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 200)
        # A center and a zoom are the region the stream would show there. A
        # full-resolution still gets the longer timeout.
        (url,), kwargs = get.call_args
        self.assertEqual(kwargs, {"timeout": 30})
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(urlsplit(url).path, "/snapshot/cam1")
        for got, want in zip(query.pop("region")[0].split(","), (0.465, 0.285, 0.715, 0.535)):
            self.assertAlmostEqual(float(got), want)
        self.assertEqual(query, {"max_size": ["1600"], "grid": ["1"], "fresh": ["1"],
                                 "full_res": ["1"]})
        self.assertEqual(r.get_json()["value"]["frame"], frame)

    def test_webcam_snapshot_from_an_older_stream_has_no_frame_description(self):
        resp = MagicMock(status_code=200, content=b"\xff\xd8jpeg", headers={})
        with patch('requests.get', return_value=resp):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot"},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertIsNone(r.get_json()["value"]["frame"])

    def test_webcam_snapshot_options_on_a_stream_from_an_older_box_say_to_restart_it(self):
        # The older streamer ignores the options and sends its own picture.
        resp = MagicMock(status_code=200, content=b"\xff\xd8jpeg", headers={})
        with patch('requests.get', return_value=resp):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot", "params": {"grid": True}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 502)
        self.assertIn("stop it and start it again", r.get_json()["error"])

    def test_webcam_snapshot_bad_option_is_400_before_any_request(self):
        for params, says in (
                ({"region": [0.5, 0.5, 0.5, 0.9]}, "region is empty"),
                ({"center": [0.5, 0.5]}, "a center (x, y) and a zoom"),
                ({"center": [0.5, 0.5], "zoom": 2, "region": [0, 0, 1, 1]}, "not both"),
                ({"max_size": 2}, "max_size")):
            with self.subTest(params=params), patch('requests.get') as get:
                r, _ = self._run_webcam(
                    {"netname": "cam1", "action": "snapshot", "params": params},
                    get_stream_info=MagicMock(return_value=self._CAM_INFO))
                self.assertEqual(r.status_code, 400)
                self.assertIn(says, r.get_json()["error"])
                get.assert_not_called()

    def test_webcam_snapshot_failure_carries_the_streamers_reason(self):
        resp = MagicMock(
            status_code=503,
            content=b"The camera would not deliver a still at 3264x2448 at 15 fps.")
        with patch('requests.get', return_value=resp):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "snapshot", "params": {"full_res": True}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 502)
        self.assertIn("would not deliver a still at 3264x2448", r.get_json()["error"])

    _VIDEO = {"width": 640, "height": 480, "fps": 30.0, "frames": 60, "camera_frames": 15,
              "stalled_s": 0.13, "duration_s": 2.0, "truncated": None, "codec": "mp4v"}

    def test_webcam_record_returns_the_video_inline(self):
        resp = MagicMock(status_code=200, content=b"an-mp4",
                         headers={"X-Lager-Video": json.dumps(self._VIDEO)})
        with patch('requests.get', return_value=resp) as get:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "record",
                 "params": {"duration": 2, "fps": 30, "max_size": 640}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 200)
        (url,), kwargs = get.call_args
        self.assertEqual(urlsplit(url).netloc, "127.0.0.1:8090")
        self.assertEqual(urlsplit(url).path, "/record/cam1")
        self.assertEqual(parse_qs(urlsplit(url).query),
                         {"duration": ["2.0"], "fps": ["30.0"], "max_size": ["640"]})
        # The streamer answers when the recording is over.
        self.assertEqual(kwargs, {"timeout": 17.0})
        import base64
        value = r.get_json()["value"]
        self.assertEqual(base64.b64decode(value["mp4_base64"]), b"an-mp4")
        self.assertEqual((value["bytes"], value["video"]), (6, self._VIDEO))
        self.assertEqual(r.get_json()["message"], "Recorded 2.0 s")

    def test_webcam_record_sends_only_what_was_asked_for(self):
        resp = MagicMock(status_code=200, content=b"an-mp4",
                         headers={"X-Lager-Video": json.dumps(self._VIDEO)})
        with patch('requests.get', return_value=resp) as get:
            self._run_webcam(
                {"netname": "cam1", "action": "record", "params": {"duration": 5}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(parse_qs(urlsplit(get.call_args.args[0]).query), {"duration": ["5.0"]})

    def test_webcam_record_bad_option_is_400_before_any_request(self):
        for params, says in (
                ({}, "duration is required"),
                ({"duration": 0.1}, "duration must be from 0.5 to 60 seconds"),
                ({"duration": "5"}, "duration must be a number"),
                ({"duration": 5, "fps": 0}, "fps must be from 1 to 60"),
                ({"duration": 5, "max_size": 2}, "max_size")):
            with self.subTest(params=params), patch('requests.get') as get:
                r, _ = self._run_webcam(
                    {"netname": "cam1", "action": "record", "params": params},
                    get_stream_info=MagicMock(return_value=self._CAM_INFO))
                self.assertEqual(r.status_code, 400)
                self.assertIn(says, r.get_json()["error"])
                get.assert_not_called()

    def test_webcam_record_without_stream_is_device_error(self):
        with patch('requests.get') as get:
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "record", "params": {"duration": 1}},
                get_stream_info=MagicMock(return_value=None))
        self.assertEqual(r.status_code, 502)
        self.assertIn("start it first", r.get_json()["error"])
        get.assert_not_called()

    def test_webcam_record_with_no_description_of_the_video_is_device_error(self):
        resp = MagicMock(status_code=200, content=b"an-mp4", headers={})
        with patch('requests.get', return_value=resp):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "record", "params": {"duration": 1}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 502)
        self.assertIn("did not describe the video", r.get_json()["error"])

    def test_webcam_record_with_a_stream_that_does_not_answer_is_device_error(self):
        import requests
        with patch('requests.get', side_effect=requests.ConnectionError("refused")):
            r, _ = self._run_webcam(
                {"netname": "cam1", "action": "record", "params": {"duration": 1}},
                get_stream_info=MagicMock(return_value=self._CAM_INFO))
        self.assertEqual(r.status_code, 502)
        self.assertIn("Recording request failed: refused", r.get_json()["error"])

    def test_webcam_record_failure_carries_the_streamers_reason(self):
        for status, body, code, says in (
                (409, b"A recording of this stream is already running.", 502, "already running"),
                (503, b"No frame available", 502, "No frame available"),
                (400, b"fps must be from 1 to 60", 400, "fps must be from 1 to 60"),
                # A stream started before the box had recording has no /record.
                (404, b"", 502, "no recording"),):
            with self.subTest(status=status), \
                    patch('requests.get', return_value=MagicMock(status_code=status, content=body)):
                r, _ = self._run_webcam(
                    {"netname": "cam1", "action": "record", "params": {"duration": 1}},
                    get_stream_info=MagicMock(return_value=self._CAM_INFO))
                self.assertEqual(r.status_code, code)
                self.assertIn(says, r.get_json()["error"])

    def test_webcam_start_already_running(self):
        start_stream = MagicMock(return_value={
            "url": "http://localhost:8090/stream.mjpg", "port": 8090,
            "already_running": True})
        r, _ = self._run_webcam(
            {"netname": "cam1", "action": "start"}, start_stream=start_stream)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["value"]["already_running"])
        self.assertIn("already running", data["message"])

    def test_webcam_start_opens_the_camera_its_address_names(self):
        start_stream = MagicMock(return_value={
            "url": "http://localhost:8090/", "port": 8090})
        with patch('lager.devices.video_id.resolve_video_device',
                   return_value="/dev/video6") as resolve:
            r, fake = self._run_webcam(
                {"netname": "cam1", "action": "start"}, start_stream=start_stream)
        self.assertEqual(r.status_code, 200)
        resolve.assert_called_once_with(None, "/dev/video0")
        fake.start_stream.assert_called_once_with(
            "cam1", "/dev/video6", "localhost", source="cli", started_by=None)

    def test_webcam_start_with_the_camera_missing_says_so(self):
        from lager.devices.video_id import VideoDeviceNotFound
        start_stream = MagicMock()
        with patch('lager.devices.video_id.resolve_video_device',
                   side_effect=VideoDeviceNotFound("No camera is on USB port 1-1")):
            r, fake = self._run_webcam(
                {"netname": "cam1", "action": "start"}, start_stream=start_stream)
        self.assertFalse(r.get_json()["success"])
        self.assertIn("USB port 1-1", r.get_json()["error"])
        fake.start_stream.assert_not_called()

    def test_webcam_start_without_video_device_is_400(self):
        r, _ = self._run_webcam(
            {"netname": "camnodev", "action": "start"},
            start_stream=MagicMock())
        self.assertEqual(r.status_code, 400)

    def test_webcam_stop(self):
        r, fake = self._run_webcam(
            {"netname": "cam1", "action": "stop"},
            stop_stream=MagicMock(return_value=True))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["value"]["stopped"])
        fake.stop_stream.assert_called_once_with("cam1")

    def test_webcam_status_running_and_not_running(self):
        info = {"url": "http://localhost:8090/stream.mjpg", "port": 8090,
                "video_device": "/dev/video0"}
        r, _ = self._run_webcam(
            {"netname": "cam1", "action": "status"},
            get_stream_info=MagicMock(return_value=info))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["value"]["running"])
        self.assertEqual(data["value"]["video_device"], "/dev/video0")

        r, _ = self._run_webcam(
            {"netname": "cam1", "action": "url"},
            get_stream_info=MagicMock(return_value=None))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertFalse(data["value"]["running"])

    # ----- router -----

    def _run_router(self, body, router=None):
        router = MagicMock() if router is None else router
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            NetMock.get_from_saved_json.return_value = router
            resp = self._post(body)
        return resp, router

    def test_router_system_info(self):
        router = MagicMock()
        router.get_system_info.return_value = {
            "name": "MikroTik", "version": "7.14", "board": "hAP ac^2"}
        r, router = self._run_router(
            {"netname": "router1", "action": "system_info"}, router)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(data["value"]["board"], "hAP ac^2")
        router.get_system_info.assert_called_once_with()

    def test_router_interface_toggle(self):
        router = MagicMock()
        r, router = self._run_router(
            {"netname": "router1", "action": "disable_interface",
             "params": {"interface": "wlan1"}}, router)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["value"],
                         {"interface": "wlan1", "disabled": True})
        router.disable_interface.assert_called_once_with("wlan1")

        r, router = self._run_router(
            {"netname": "router1", "action": "enable_interface",
             "params": {"interface": "wlan1"}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["value"]["disabled"])

    def test_router_generic_params_pass_through(self):
        router = MagicMock()
        router.add_bandwidth_limit.return_value = {"name": "limit-1"}
        r, router = self._run_router(
            {"netname": "router1", "action": "add_bandwidth_limit",
             "params": {"target": "192.168.88.10", "max_limit": "1M/1M"}},
            router)
        self.assertEqual(r.status_code, 200)
        router.add_bandwidth_limit.assert_called_once_with(
            target="192.168.88.10", max_limit="1M/1M", name=None)

    def test_router_missing_param_is_400(self):
        r, _ = self._run_router(
            {"netname": "router1", "action": "disable_interface"})
        self.assertEqual(r.status_code, 400)

    def test_router_api_error_is_502(self):
        router = MagicMock()
        router.get_system_info.side_effect = Exception("connection refused")
        r, _ = self._run_router(
            {"netname": "router1", "action": "system_info"}, router)
        self.assertEqual(r.status_code, 502)

    def test_router_unloadable_net_is_502(self):
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            NetMock.get_from_saved_json.return_value = None
            r = self._post({"netname": "router1", "action": "system_info"})
        self.assertEqual(r.status_code, 502)

    def test_router_unknown_action_is_400(self):
        r, _ = self._run_router({"netname": "router1", "action": "bogus"})
        self.assertEqual(r.status_code, 400)

    # ----- generic dispatch -----

    def test_unknown_action_is_400(self):
        r, _ = self._run({"netname": "adc1", "action": "output_high"})
        self.assertEqual(r.status_code, 400)

    def test_unsupported_role_is_501(self):
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            r = self._post({"netname": "batt1", "action": "read"})
        self.assertEqual(r.status_code, 501)

    def test_the_501_case_is_still_a_real_unsupported_role(self):
        """Guard the test above against becoming vacuous.

        Roles keep migrating onto this endpoint, and each migration can
        silently turn the 501 test into an assertion about a supported role
        (which is what happened when scope gained a handler). If this fails,
        pick another unhandled role for batt1 rather than deleting the test.
        """
        self.assertNotIn('battery', net_command.ROLE_ACTIONS)

    def test_scope_role_is_supported(self):
        """Scope nets are driven over /net/command, not 501'd.

        The web UI's CLI, the terminal CLI and the Python driver all reach
        the hardware through this endpoint, so a scope net answering 501
        breaks every one of them at once.
        """
        self.assertIn('scope', net_command.ROLE_ACTIONS)
        self.assertIn('scope-channel', net_command.ROLE_ACTIONS)

        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            r = self._post({"netname": "scope1", "action": "enable_net"})

        self.assertNotEqual(r.status_code, 501)
        self.assertNotEqual(r.status_code, 400,
                            'enable_net should be a recognized scope action')

    def test_the_instrument_net_takes_the_device_wide_actions(self):
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            r = self._post({"netname": "pico1", "action": "start_capture"})

        self.assertNotEqual(r.status_code, 400)
        self.assertNotEqual(r.status_code, 501)

    def test_a_channel_action_on_the_instrument_says_which_net_to_use(self):
        """There is no channel to pick, and the driver's fallback is A."""
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            r = self._post({"netname": "pico1", "action": "set_coupling",
                            "params": {"coupling": "ac"}})

        self.assertEqual(r.status_code, 400)
        self.assertIn('scope1', r.get_json().get('error', ''))

    def test_unknown_net_is_404(self):
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = SAVED_NETS
            r = self._post({"netname": "nope", "action": "read"})
        self.assertEqual(r.status_code, 404)

    def test_hardware_error_is_502(self):
        dev = MagicMock()
        dev.input.side_effect = net_command.DeviceError("Resource busy")
        r, _ = self._run({"netname": "adc1", "action": "read"}, dev)
        self.assertEqual(r.status_code, 502)

    def test_missing_fields_is_400(self):
        r = self._post({"netname": "adc1"})
        self.assertEqual(r.status_code, 400)

    # ----- malformed requests -----
    # Each of these raised inside the route and came back as a 500.

    def test_a_body_that_is_not_json_is_400(self):
        r = self.client.post('/net/command', data='{"netname": ',
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_a_body_that_is_not_an_object_is_400(self):
        r = self._post(["adc1", "read"])
        self.assertEqual(r.status_code, 400)

    def test_params_that_are_not_an_object_are_400(self):
        r, dev = self._run({"netname": "adc1", "action": "read",
                            "params": "channel=1"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(dev.method_calls, [])

    def test_a_role_that_is_not_a_string_is_400(self):
        r, _ = self._run({"netname": "adc1", "action": "read",
                          "role": ["adc"]})
        self.assertEqual(r.status_code, 400)

    def test_a_number_that_is_not_one_is_400(self):
        r, dev = self._run({"netname": "scope1", "action": "set_scale",
                            "params": {"volts_per_div": [1]}})
        self.assertEqual(r.status_code, 400)
        self.assertIn('volts_per_div', r.get_json()['error'])

    def test_a_reading_that_is_not_a_number_is_sent_as_null(self):
        """Python writes NaN, which is not JSON; a browser rejects the reply.

        A cursor over a gap in the capture has no voltage under it, and that
        reached the web UI as a reply its JSON parser threw away.
        """
        import json
        dev = MagicMock()
        dev.measure_cursors.return_value = {
            "cursors": {"time": [0.0, 1e-3]},
            "readings": {"t1": 0.0, "t2": 1e-3, "delta_t": 1e-3,
                         "frequency": 1e3, "trace_v1": float('nan'),
                         "trace_v2": float('inf')}}
        r, _ = self._run({"netname": "pico1", "action": "measure_cursor"}, dev)
        self.assertEqual(r.status_code, 200)

        def refuse(constant):
            raise ValueError("not JSON: %s" % constant)

        body = json.loads(r.get_data(as_text=True), parse_constant=refuse)
        readings = body['value']['readings']
        self.assertIsNone(readings['trace_v1'])
        self.assertIsNone(readings['trace_v2'])
        self.assertEqual(readings['frequency'], 1e3)


class TestReadFormatting(unittest.TestCase):
    """A read's message drops float noise; its value stays exact (#784)."""

    def test_a_scaled_reading_prints_without_float_noise(self):
        out = net_command._ok_read(0.49987 * 100, "%")
        self.assertEqual(out['message'], "49.987 %")
        self.assertEqual(out['value'], 0.49987 * 100)

    def test_a_precise_reading_keeps_its_digits(self):
        self.assertEqual(net_command._ok_read(1.2345678, "V")['message'], "1.2345678 V")
        self.assertEqual(net_command._ok_read(3.3, "V")['message'], "3.3 V")


class TestAudioNetCommand(unittest.TestCase):
    """The ``audio`` role: in-process capture, no hardware_service proxy.

    ``capture._spawn`` is faked with PCM the test wants "heard", so the real
    service, analysis and response shaping run.
    """

    NETS = [{"name": "mic1", "role": "audio", "instrument": "Logitech_BRIO_HD",
             "address": "USB0::0x046D::0x085E::SER::INSTR", "pin": "hw:CARD=BRIO"}]
    CARD = {"card": 3, "id": "BRIO", "vid": "046d", "pid": "085e",
            "serial": "SER", "product": "BRIO", "port_path": "1-2"}

    def setUp(self):
        self.client = _make_client()

    def _hear(self, signal):
        import numpy as np
        from lager.automation.audio import capture, service

        # The capture discards its first SETTLE_S; the signal starts after it.
        settle = np.zeros(int(round(capture.SETTLE_S * capture.RATE)), dtype="<i2")
        pcm = settle.tobytes() + np.asarray(signal, dtype="<i2").tobytes()

        class Proc:
            def __init__(self):
                import io
                self.stdout, self.stderr = io.BytesIO(pcm), io.BytesIO(b"")
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0

            def kill(self):
                self.returncode = -9

        return [
            patch.object(capture, "_spawn", lambda argv: Proc()),
            patch.object(service, "resolve_audio_card", lambda address, saved: self.CARD),
        ]

    def _post(self, action, params=None, signal=None, nets=None):
        import numpy as np
        if signal is None:
            signal = np.zeros(48000 * 3, dtype="<i2")
        patches = self._hear(signal)
        with patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = nets or self.NETS
            for p in patches:
                p.start()
            try:
                return self.client.post('/net/command', json={
                    "netname": "mic1", "action": action, "params": params or {}})
            finally:
                for p in patches:
                    p.stop()

    @staticmethod
    def _tone(freq, amplitude, seconds):
        import numpy as np
        t = np.arange(int(48000 * seconds)) / 48000
        return np.round(amplitude * 32767 * np.sin(2 * np.pi * freq * t))

    def test_level_reports_the_band_and_dominant_frequency(self):
        r = self._post("level", {"duration": 1.0, "band": [150, 250]},
                       signal=self._tone(200, 0.5, 1.0))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["success"])
        self.assertAlmostEqual(data["value"]["dominant_hz"], 200, delta=2)
        self.assertIn("band_dbfs", data["value"])
        self.assertIn("dominant 200 Hz", data["message"])

    def test_detect_answers_present_against_a_baseline(self):
        r = self._post("detect", {"duration": 1.0, "band": [150, 250],
                                  "baseline_dbfs": -90.0, "margin_db": 10},
                       signal=self._tone(200, 0.05, 1.0))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["value"]["present"])
        self.assertIn("Sound present", data["message"])

    def test_detect_without_a_threshold_is_a_400(self):
        r = self._post("detect", {"duration": 1.0})
        self.assertEqual(r.status_code, 400)
        self.assertIn("no threshold", r.get_json()["error"])

    def test_a_bad_duration_is_a_400(self):
        r = self._post("level", {"duration": 500})
        self.assertEqual(r.status_code, 400)

    def test_wait_for_sound_reports_the_onset(self):
        import numpy as np
        signal = np.concatenate([np.zeros(48000), self._tone(200, 0.3, 1.0)])
        r = self._post("wait-for-sound", {"timeout": 2.0, "band": [150, 250],
                                          "threshold_dbfs": -40.0}, signal=signal)
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["value"]["met"])
        self.assertAlmostEqual(data["value"]["after_s"], 1.0, delta=0.01)

    def test_a_timed_out_wait_is_a_normal_answer_not_an_error(self):
        r = self._post("wait-for-sound", {"timeout": 1.0, "threshold_dbfs": -40.0})
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertFalse(data["value"]["met"])

    def test_record_returns_a_wav(self):
        import base64
        import io
        import wave
        r = self._post("record", {"duration": 1.0}, signal=self._tone(200, 0.3, 1.0))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        with wave.open(io.BytesIO(base64.b64decode(data["value"]["wav_base64"]))) as clip:
            self.assertEqual((clip.getnchannels(), clip.getframerate()), (1, 48000))
            self.assertEqual(clip.getnframes(), 48000)

    def test_spectrum_lists_the_tones(self):
        r = self._post("spectrum", {"duration": 2.0, "peaks": 1},
                       signal=self._tone(1000, 0.1, 2.0))
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertAlmostEqual(data["value"]["peaks"][0]["hz"], 1000, delta=0.1)
        self.assertIn("1000.0 Hz", data["message"])

    def test_spectrum_of_silence_says_there_is_no_tone(self):
        data = self._post("spectrum", {"duration": 1.0}).get_json()
        self.assertEqual(data["value"]["peaks"], [])
        self.assertIn("No tone", data["message"])

    def test_spectrogram_returns_a_png(self):
        import base64
        r = self._post("spectrogram", {"duration": 1.0, "band": [500, 1500]},
                       signal=self._tone(1000, 0.1, 1.0))
        value = r.get_json()["value"]
        self.assertEqual(r.status_code, 200)
        png = base64.b64decode(value["png_base64"])
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(value["bytes"], len(png))
        self.assertEqual(value["band_hz"], [500, 1500])

    def test_a_missing_sound_card_is_a_502(self):
        from lager.automation.audio import audio_id, service

        def gone(address, saved):
            raise audio_id.AudioDeviceNotFound("No sound card for 046d:085e")

        with patch.object(service, "resolve_audio_card", gone), \
                patch('lager.http_handlers.net_command.Net') as NetMock:
            NetMock.get_local_nets.return_value = self.NETS
            r = self.client.post('/net/command', json={
                "netname": "mic1", "action": "level", "params": {}})
        self.assertEqual(r.status_code, 502)
        self.assertIn("No sound card", r.get_json()["error"])

    def test_an_unknown_action_is_a_400(self):
        r = self._post("shout")
        self.assertEqual(r.status_code, 400)


if __name__ == '__main__':
    unittest.main()
