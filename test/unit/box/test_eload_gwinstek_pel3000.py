# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the GW Instek PEL-3000 electronic load driver and its wiring.

The driver is exercised against a fake SCPI transport that records writes and
answers queries from a script, with replies in the forms a PEL-3031E (firmware
V1.07) gives. The port lookup is patched, so no tty is opened.
"""

from __future__ import annotations

from collections import defaultdict, deque
from unittest.mock import MagicMock, call, patch

import pytest
from lager.dispatchers import helpers
from lager.exceptions import DeviceNotFoundError, ELoadBackendError
from lager.http_handlers.usb_scanner import CHANNEL_MAPS, SUPPORTED_USB
from lager.power.eload import gwinstek_pel3000 as pel
from lager.power.eload.dispatcher import ELoadDispatcher

_IDN = "GW,PEL-3031E,GES160052,V1.07"
_ADDRESS = "USB0::0x2184::0x000D::GES160052::INSTR"
_TTY = "/dev/ttyACM2"
_NO_ERROR = '+0, "No error."'


class FakeSCPI:
    """A pyvisa resource stand-in that logs every command in order.

    ``replies`` maps a query to a queue of answers; an answer that is an
    exception is raised. A query with an empty queue answers from
    ``defaults``.
    """

    defaults = {
        "*IDN?": _IDN,
        ":SYSTem:ERRor?": _NO_ERROR,
        ":MODE?": "CC",
        ":INPut?": "0",
        ":MEASure:CURRent?": "1.199",
        ":MEASure:VOLTage?": "3.998",
        ":MEASure:POWer?": "4.79",
        ":CURRent:VA?": "1.200",
        ":VOLTage:VA?": "140.000",
        ":RESistance:VA?": "100.0",
        ":CONDuctance:VA?": "10",
        ":POWer:VA?": "0.00",
        ":CRUNit?": "OHM",
        ":CRANge?": "High",
        ":VON?": "Latch:ON, 0.00",
        ":STATus:QUEStionable:CONDition?": "0",
        ":STATus:QUEStionable:EVENt?": "0",
    }

    def __init__(self, replies: dict[str, list] | None = None) -> None:
        self.log: list[str] = []
        self.replies: defaultdict[str, deque] = defaultdict(deque)
        self.load(replies or {})
        self.closed = False
        self.flushes: list = []

    def flush(self, mask) -> None:
        # Logged apart from ``log``, which holds only what was sent to the load.
        self.flushes.append((len(self.log), mask))

    def load(self, replies: dict[str, list]) -> None:
        for query, answers in replies.items():
            self.replies[query].extend(answers)

    def write(self, command: str) -> None:
        self.log.append(command)

    def query(self, command: str) -> str:
        self.log.append(command)
        if self.replies[command]:
            answer = self.replies[command].popleft()
            if isinstance(answer, Exception):
                raise answer
            return answer
        return self.defaults.get(command, "0")

    def writes(self) -> list[str]:
        return [c for c in self.log if not c.endswith("?")]

    def close(self) -> None:
        self.closed = True


def _driver(replies: dict[str, list] | None = None) -> tuple[pel.GWInstekPEL3000, FakeSCPI]:
    fake = FakeSCPI(replies)
    driver = pel.GWInstekPEL3000({"name": "eload1", "address": _ADDRESS}, raw_resource=fake)
    return driver, fake


def _opened(fake: FakeSCPI, tty: str | None = _TTY):
    """Patch the port lookup and pyvisa so the driver's open lands on ``fake``."""
    rm = MagicMock()
    rm.open_resource.return_value = fake
    return (
        patch.object(pel.serial_id, "resolve_tty", return_value=tty),
        patch.object(pel.pyvisa, "ResourceManager", return_value=rm),
        rm,
    )


class TestAddressResolution:

    def test_usb_address_resolves_by_vid_pid_and_serial(self):
        with patch.object(pel.serial_id, "resolve_tty", return_value=_TTY) as resolve:
            assert pel._tty_for_address(_ADDRESS) == _TTY
        resolve.assert_called_once_with("2184", "000D", serial="GES160052")

    @pytest.mark.parametrize("address, tty", [
        ("ASRL/dev/ttyACM0::INSTR", "/dev/ttyACM0"),
        ("/dev/serial/by-id/usb-GW_PEL-3000_GES160052-if00",
         "/dev/serial/by-id/usb-GW_PEL-3000_GES160052-if00"),
    ])
    def test_tty_forms_are_used_as_given(self, address, tty):
        assert pel._tty_for_address(address) == tty

    def test_unknown_address_form_is_none(self):
        assert pel._tty_for_address("TCPIP::10.0.0.5::INSTR") is None


class TestOpen:

    def test_opens_the_tty_as_asrl_with_pyvisa_py(self):
        fake = FakeSCPI()
        resolve, resource_manager, rm = _opened(fake)
        with resolve, resource_manager as rm_cls:
            driver = pel.GWInstekPEL3000({"address": _ADDRESS})
        rm_cls.assert_called_once_with("@py")
        rm.open_resource.assert_called_once_with(f"ASRL{_TTY}::INSTR")
        assert fake.read_termination == "\n"
        assert fake.write_termination == "\n"
        assert driver.idn == _IDN
        # Stale errors are drained so they are not blamed on the first write.
        assert fake.log == ["*IDN?", ":SYSTem:ERRor?"]

    def test_unplugged_load_is_device_not_found(self):
        resolve, resource_manager, _ = _opened(FakeSCPI(), tty=None)
        with resolve, resource_manager:
            with pytest.raises(DeviceNotFoundError, match="not connected"):
                pel.GWInstekPEL3000({"address": _ADDRESS})

    def test_other_instrument_on_the_port_is_refused(self):
        fake = FakeSCPI({"*IDN?": ["Rigol Technologies,DL3021,DL3A0000,00.01"]})
        resolve, resource_manager, _ = _opened(fake)
        with resolve, resource_manager:
            with pytest.raises(DeviceNotFoundError, match="not a GW Instek PEL-3000"):
                pel.GWInstekPEL3000({"address": _ADDRESS})
        assert fake.closed

    def test_missing_address_is_an_error(self):
        with pytest.raises(ValueError):
            pel.GWInstekPEL3000({})

    def test_open_discards_stale_input_before_idn(self):
        fake = FakeSCPI()
        resolve, resource_manager, _ = _opened(fake)
        with resolve, resource_manager:
            pel.GWInstekPEL3000({"address": _ADDRESS})
        assert fake.flushes == [(0, pel.pyvisa.constants.BufferOperation.discard_read_buffer)]

    def test_replugged_load_is_reopened_on_its_new_tty(self):
        first, second = FakeSCPI(), FakeSCPI({":MEASure:VOLTage?": ["5.000"]})
        resolve, resource_manager, rm = _opened(first)
        rm.open_resource.side_effect = [first, second]
        with resolve, resource_manager:
            driver = pel.GWInstekPEL3000({"address": _ADDRESS})
        with patch.object(pel.serial_id, "resolve_tty", return_value="/dev/ttyACM3"), \
                patch.object(pel.pyvisa, "ResourceManager", return_value=rm), \
                patch.object(pel.serial_id, "port_exists", side_effect=lambda t: t != _TTY):
            assert driver.measured_voltage() == 5.0
        assert first.closed
        assert rm.open_resource.call_args_list[-1] == call("ASRL/dev/ttyACM3::INSTR")
        assert driver._opened_tty == "/dev/ttyACM3"

    def test_stale_session_on_the_same_tty_is_reopened_and_retried(self):
        first = FakeSCPI({":MEASure:VOLTage?": [OSError("device reports readiness to read")]})
        second = FakeSCPI({":MEASure:VOLTage?": ["5.000"]})
        resolve, resource_manager, rm = _opened(first)
        rm.open_resource.side_effect = [first, second]
        with resolve, resource_manager, \
                patch.object(pel.serial_id, "port_exists", return_value=True):
            driver = pel.GWInstekPEL3000({"address": _ADDRESS})
            assert driver.measured_voltage() == 5.0
        assert first.closed and rm.open_resource.call_count == 2

    def test_timeout_discards_the_late_reply_and_does_not_reopen(self):
        timeout = pel.pyvisa.errors.VisaIOError(pel.pyvisa.constants.StatusCode.error_timeout)
        fake = FakeSCPI({":MEASure:VOLTage?": [timeout]})
        resolve, resource_manager, rm = _opened(fake)
        with resolve, resource_manager, \
                patch.object(pel.serial_id, "port_exists", return_value=True):
            driver = pel.GWInstekPEL3000({"address": _ADDRESS})
            fake.flushes.clear()
            with pytest.raises(pel.pyvisa.errors.VisaIOError):
                driver.measured_voltage()
        assert fake.flushes == [(len(fake.log), pel.pyvisa.constants.BufferOperation.discard_read_buffer)]
        assert rm.open_resource.call_count == 1 and not fake.closed

    def test_injected_resource_is_not_reopened(self):
        driver, _ = _driver({":MEASure:VOLTage?": [OSError("gone")]})
        with pytest.raises(OSError):
            driver.measured_voltage()

    def test_connection_is_dead_once_its_tty_is_gone(self):
        driver, _ = _driver()
        driver._opened_tty = _TTY
        with patch.object(pel.serial_id, "port_exists", return_value=False):
            assert driver._is_connection_alive() is False
        with patch.object(pel.serial_id, "port_exists", return_value=True):
            assert driver._is_connection_alive() is True


class TestModeAndSetpoints:

    @pytest.mark.parametrize("mode, scpi", [
        ("CC", ":MODE CC"), ("cv", ":MODE CV"), ("CR", ":MODE CR"),
        ("CP", ":MODE CP"), ("CW", ":MODE CP"),
    ])
    def test_mode_set(self, mode, scpi):
        current = "CRCV" if scpi != ":MODE CR" else "CCCV"
        driver, fake = _driver({":MODE?": [current]})
        driver.mode(mode)
        assert fake.writes() == [scpi]

    def test_mode_already_set_sends_no_write(self):
        # A :MODE write could turn the input off, so re-asserting the mode must not send one.
        driver, fake = _driver({":INPut?": ["1"]})
        driver.mode("CC")
        assert fake.writes() == []

    @pytest.mark.parametrize("input_reply", ["1", ""])
    def test_mode_change_refused_unless_the_input_is_known_to_be_off(self, input_reply):
        driver, fake = _driver({":INPut?": [input_reply]})
        with pytest.raises(ELoadBackendError, match="input off before changing the mode to CR"):
            driver.mode("CR")
        assert fake.writes() == []

    @pytest.mark.parametrize("current, mode", [
        ("CCCV", "CC"), ("CRCV", "CR"), ("CPCV", "CP"), ("CPCV", "CW"),
    ])
    @pytest.mark.parametrize("input_reply", ["1", "0"])
    def test_plus_cv_mode_counts_as_its_base_mode(self, current, mode, input_reply):
        # With the input on the request is not refused; with it off the +CV is not dropped.
        driver, fake = _driver({":MODE?": [current], ":INPut?": [input_reply]})
        driver.mode(mode)
        assert fake.writes() == []

    def test_cc_setpoint_in_cccv_with_the_input_on_only_writes_the_value(self):
        driver, fake = _driver({":MODE?": ["CCCV"], ":INPut?": ["1"]})
        driver.apply_setpoint("cc", 0.5)
        assert fake.writes() == [":CURRent:VA 0.5"]

    def test_mode_read_returns_the_instruments_name(self):
        driver, _ = _driver({":MODE?": ["CCCV"]})
        assert driver.mode() == "CCCV"

    def test_invalid_mode_is_refused_before_any_write(self):
        driver, fake = _driver()
        with pytest.raises(ValueError):
            driver.mode("XX")
        assert fake.log == []

    @pytest.mark.parametrize("kind, writes", [
        ("cc", [":MODE CC", ":CURRent:VA 1.2"]),
        ("cv", [":MODE CV", ":VOLTage:VA 1.2"]),
        ("cr", [":MODE CR", ":RESistance:VA 1.2"]),
        ("cp", [":MODE CP", ":POWer:VA 1.2"]),
    ])
    def test_apply_setpoint_sets_mode_then_value(self, kind, writes):
        driver, fake = _driver({":MODE?": ["CRCV" if kind == "cc" else "CCCV"]})
        driver.apply_setpoint(kind, 1.2)
        assert fake.writes() == writes

    def test_cc_setpoint_with_the_input_on_in_cc_only_writes_the_value(self):
        driver, fake = _driver({":INPut?": ["1"]})
        driver.apply_setpoint("cc", 1.2)
        assert fake.writes() == [":CURRent:VA 1.2"]

    def test_apply_setpoint_returns_the_instruments_value(self):
        driver, _ = _driver({":CURRent:VA?": ["0.600"]})
        assert driver.apply_setpoint("cc", 1.2) == pytest.approx(0.6)

    def test_refused_write_raises_with_the_instrument_error(self):
        driver, _ = _driver({":SYSTem:ERRor?": ['-222, "Data out of range"', _NO_ERROR]})
        with pytest.raises(ELoadBackendError, match="Data out of range"):
            driver.apply_setpoint("cc", 99)

    def test_read_setpoint(self):
        driver, fake = _driver()
        assert driver.read_setpoint("cc") == pytest.approx(1.2)
        assert fake.writes() == []

    @pytest.mark.parametrize("kind", ["xx", "", None])
    def test_unknown_setpoint_kind(self, kind):
        driver, _ = _driver()
        with pytest.raises(ValueError):
            driver.apply_setpoint(kind, 1)
        with pytest.raises(ValueError):
            driver.read_setpoint(kind)

    def test_negative_current_is_refused(self):
        driver, fake = _driver()
        with pytest.raises(ValueError):
            driver.current(-0.1)
        assert fake.writes() == []

    def test_resistance_in_mho_units_goes_through_conductance(self):
        driver, fake = _driver({":CRUNit?": ["MHO", "MHO", "MHO"], ":CONDuctance:VA?": ["250", "250"]})
        driver.resistance(4.0)
        assert fake.writes() == [":CONDuctance:VA 250.0"]
        assert driver.resistance() == pytest.approx(4.0)

    def test_resistance_the_load_turns_into_open_raises(self):
        # Out of range, the load queues no error; it sets CR to open (9.9e37).
        driver, fake = _driver({":RESistance:VA?": ["9.9e37"]})
        with pytest.raises(ELoadBackendError, match="set CR to open"):
            driver.apply_setpoint("cr", 10000)
        assert fake.writes() == [":MODE CR", ":RESistance:VA 10000.0"]

    def test_resistance_open_in_mho_units_raises(self):
        driver, _ = _driver({":CRUNit?": ["MHO", "MHO"], ":CONDuctance:VA?": ["0"]})
        with pytest.raises(ELoadBackendError, match="set CR to open"):
            driver.resistance(10000)

    def test_setpoint_reply_with_unit_suffix(self):
        driver, _ = _driver({":CURRent:VA?": ["1.0A"]})
        assert driver.current() == pytest.approx(1.0)

    def test_reply_without_a_number_raises(self):
        driver, _ = _driver({":MEASure:CURRent?": [""]})
        with pytest.raises(ELoadBackendError, match="no number"):
            driver.measured_current()


class TestInputVonAndStatus:

    def test_enable_and_disable(self):
        driver, fake = _driver()
        driver.enable()
        driver.disable()
        assert fake.writes() == [":INPut ON", ":INPut OFF"]

    @pytest.mark.parametrize("reply, state", [("1", True), ("0", False), ("", None)])
    def test_input_state(self, reply, state):
        driver, _ = _driver({":INPut?": [reply]})
        assert driver.input_state() is state

    def test_measurements(self):
        driver, _ = _driver()
        assert driver.measured_current() == pytest.approx(1.199)
        assert driver.measured_voltage() == pytest.approx(3.998)
        assert driver.measured_power() == pytest.approx(4.79)

    @pytest.mark.parametrize("reply, latch, volts", [
        ("Latch:ON, 0.00", True, 0.0),
        ("Latch OFF, 10.000", False, 10.0),
    ])
    def test_von_read(self, reply, latch, volts):
        driver, _ = _driver({":VON?": [reply, reply]})
        assert driver.von() == pytest.approx(volts)
        assert driver.von_latch() is latch

    def test_von_set(self):
        driver, fake = _driver()
        driver.von(2.5)
        driver.von_latch(False)
        assert fake.writes() == [":VON 2.5", ":VON LOFF"]

    def test_protection_bits(self):
        driver, _ = _driver({":STATus:QUEStionable:CONDition?": ["2049"]})
        assert driver.protection_status() == ["OV", "REV"]

    def test_von_composites(self):
        driver, fake = _driver({":VON?": ["Latch:OFF, 2.50"]})
        assert driver.apply_von(2.5, False) == {"von": 2.5, "von_latch": False}
        assert fake.writes() == [":VON 2.5", ":VON LOFF"]
        assert driver.read_von() == {"von": 0.0, "von_latch": True}

    def test_apply_von_sets_only_what_is_given(self):
        driver, fake = _driver()
        driver.apply_von(latch=True)
        assert fake.writes() == [":VON LON"]


class TestTripStatus:

    def test_poll(self):
        driver, fake = _driver({":INPut?": ["1"], ":STATus:QUEStionable:EVENt?": ["16"]})
        assert driver.trip_status() == {
            "input_enabled": True,
            "protection": [],
            "tripped": ["OT"],
            "measured_current": pytest.approx(1.199),
            "measured_voltage": pytest.approx(3.998),
        }

    def test_event_filter_is_set_once_per_session(self):
        # Every condition must latch in the Event register as it starts.
        driver, fake = _driver()
        driver.trip_status()
        driver.trip_status()
        assert fake.writes() == [":STATus:QUEStionable:PTRansition 3611"]
        assert fake.log.count(":STATus:QUEStionable:EVENt?") == 2

    def test_a_trip_that_turned_the_input_off_is_still_named(self):
        # The condition has cleared; the latched event says what happened.
        driver, _ = _driver({":INPut?": ["0"], ":STATus:QUEStionable:CONDition?": ["0"],
                             ":STATus:QUEStionable:EVENt?": ["2"]})
        status = driver.trip_status()
        assert status["input_enabled"] is False
        assert status["protection"] == []
        assert status["tripped"] == ["OC"]

    def test_errors_drains_until_no_error(self):
        driver, _ = _driver({":SYSTem:ERRor?": ['-113, "Undefined header"', _NO_ERROR]})
        assert driver.errors() == ['-113, "Undefined header"']

    def test_state_dict(self):
        driver, fake = _driver({":INPut?": ["1"]})
        state = driver.get_state_dict()
        assert state == {
            "mode": "CC",
            "input_enabled": True,
            "measured_voltage": pytest.approx(3.998),
            "measured_current": pytest.approx(1.199),
            "measured_power": pytest.approx(4.79),
            "von": 0.0,
            "von_latch": True,
            "current_range": "High",
            "protection": [],
            "current_setting": pytest.approx(1.2),
        }
        assert fake.writes() == []

    def test_state_dict_in_a_plus_cv_mode_reports_the_base_setpoint(self):
        driver, _ = _driver({":MODE?": ["CPCV"]})
        assert "power_setting" in driver.get_state_dict()


class TestCurrentRange:

    def test_read(self):
        driver, fake = _driver()
        assert driver.current_range() == "High"
        assert driver.read_current_range() == {
            "current_range": "High", "current_setting": pytest.approx(1.2)}
        assert fake.writes() == []

    @pytest.mark.parametrize("name, scpi", [
        ("LOW", ":CRANge LOW"), ("high", ":CRANge HIGH"),
        ("Mid", ":CRANge MIDDle"), ("middle", ":CRANge MIDDle"),
    ])
    def test_set_with_the_input_off(self, name, scpi):
        driver, fake = _driver()
        driver.current_range(name)
        assert fake.writes() == [scpi]
        assert ":INPut?" in fake.log

    def test_apply_returns_the_new_range_and_its_cc_setpoint(self):
        # Each range keeps its own setpoint, so the reply shows the one it brings back.
        driver, _ = _driver({":CRANge?": ["Low"], ":CURRent:VA?": ["0.100"]})
        assert driver.apply_current_range("low") == {
            "current_range": "Low", "current_setting": pytest.approx(0.1)}

    def test_invalid_name_is_refused_before_any_command(self):
        driver, fake = _driver()
        with pytest.raises(ValueError, match="HIGH or LOW"):
            driver.current_range("auto")
        assert fake.log == []

    @pytest.mark.parametrize("input_reply", ["1", ""])
    def test_refused_unless_the_input_is_known_to_be_off(self, input_reply):
        driver, fake = _driver({":INPut?": [input_reply]})
        with pytest.raises(ELoadBackendError, match="input off"):
            driver.current_range("LOW")
        assert fake.writes() == []

    def test_range_the_model_lacks_raises_with_the_instrument_error(self):
        # A PEL-3000E has no Mid range.
        driver, _ = _driver({":SYSTem:ERRor?": ['-224, "Illegal parameter value"', _NO_ERROR]})
        with pytest.raises(ELoadBackendError, match="Illegal parameter value"):
            driver.current_range("mid")


class TestWiring:

    @pytest.mark.parametrize("instrument", ["GWInstek_PEL3000", "gw_instek_pel-3031e", "PEL-3031E"])
    def test_dispatcher_and_hardware_service_module(self, instrument):
        assert ELoadDispatcher()._choose_driver(instrument) is pel.GWInstekPEL3000
        assert helpers._eload_module_for_instrument(instrument) == "gwinstek_pel3000"

    def test_rigol_routing_is_unchanged(self):
        assert helpers._eload_module_for_instrument("Rigol_DL3021") == "rigol_dl3021"

    def test_scanner_tables(self):
        assert SUPPORTED_USB["GWInstek_PEL3000"] == {
            "vid": "2184", "pid": "000d", "net_type": ["eload"]}
        assert CHANNEL_MAPS["GWInstek_PEL3000"] == {"eload": ["1"]}

    @pytest.mark.parametrize("device_type", ["gwinstek_pel3000", _ADDRESS])
    def test_net_mapper_uses_dl3000_function_mapper(self, device_type):
        from lager.nets import net as net_mod
        from lager.nets.mappers.rigol_dl3000 import RigolDL3000FunctionMapper
        mapper = net_mod.mapper_factory(
            MagicMock(), device_type,
            {"instrument": "GWInstek_PEL3000", "address": _ADDRESS})
        assert isinstance(mapper, RigolDL3000FunctionMapper)
        assert mapper.device.device_name == "gwinstek_pel3000"
        # Driver-only methods reach the driver through the mapper.
        with patch.object(type(mapper.device), "invoke", return_value=None) as invoke:
            mapper.von(2.0)
            mapper.current_range("LOW")
        assert invoke.call_args_list == [call("von", 2.0), call("current_range", "LOW")]

    def test_create_device_factory(self):
        fake = FakeSCPI()
        device = pel.create_device({"address": _ADDRESS}, raw_resource=fake)
        assert isinstance(device, pel.GWInstekPEL3000)
