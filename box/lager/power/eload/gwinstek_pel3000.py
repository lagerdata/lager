# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""GW Instek PEL-3000 / PEL-3000E series DC electronic load.

The PEL-3000 has no USB-TMC interface. Its rear USB-B port is a USB CDC ACM
virtual COM port (VID:PID 2184:000d, ``/dev/ttyACM*``), so this driver opens
an ASRL resource over pyvisa-py, as the EA and DP700 drivers do.

The saved net keeps the scanner's ``USB0::0x2184::0x000D::<serial>::INSTR``
address. It is the net's identity and hardware_service's lock key, but it is
not openable: the live tty is looked up from the USB serial at every open,
because the ttyACM number changes when the load is replugged.

Commands follow the PEL-3000E programming manual. A write the instrument
refuses only shows in its error queue, so every write here is followed by a
``:SYSTem:ERRor?`` drain that raises on the first error.
"""

from __future__ import annotations

import re
from typing import Optional

try:
    import pyvisa  # type: ignore
except (ImportError, ModuleNotFoundError):  # pragma: no cover - box always has it
    pyvisa = None

from lager.devices import serial_id
from lager.util.on_off import parse_on_off
from .eload_net import ELoadNet, ELoadBackendError, DeviceNotFoundError, LibraryMissingError

GREEN = '\033[92m'
RESET = '\033[0m'

VID = "2184"
PID = "000d"

_VISA_TIMEOUT_MS = 3000

# More than this many queued errors means the drain is not converging.
_MAX_ERROR_DRAIN = 16

# The load's reply for a value it has none for, e.g. the resistance of an open CR setting.
_OVERFLOW = 9.9e37

# :CRANge arguments by name. The PEL-3000E has High and Low; older PEL-3000 models add Mid.
CURRENT_RANGES = {"HIGH": "HIGH", "MID": "MIDDle", "MIDDLE": "MIDDle", "LOW": "LOW"}

_USB_ADDRESS_RE = re.compile(
    r"^USB\d*::0x([0-9A-Fa-f]{4})::0x([0-9A-Fa-f]{4})::([^:]+)::INSTR$")
_NUMBER_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_VON_RE = re.compile(r"Latch\s*:?\s*(ON|OFF)\s*,\s*(\S+)", re.IGNORECASE)

# Questionable Status Condition register bit weights.
QUESTIONABLE_BITS = {
    1: "OV",      # over voltage
    2: "OC",      # over current
    8: "OP",      # over power
    16: "OT",     # over temperature
    512: "UV",    # under voltage
    1024: "EXT",  # external alarm (parallel unit fault)
    2048: "REV",  # reverse input voltage
}


def _tty_for_address(address: str) -> Optional[str]:
    """The live ``/dev/tty*`` for a saved address, or None if not plugged in.

    Accepts the scanner's ``USB0::0x2184::0x000D::<serial>::INSTR`` form, a
    durable ``serial://`` address, ``ASRL/dev/ttyACM0::INSTR`` and a bare
    ``/dev/...`` path.
    """
    addr = (address or "").strip()
    match = _USB_ADDRESS_RE.match(addr)
    if match:
        vid, pid, serial = match.groups()
        return serial_id.resolve_tty(vid, pid, serial=serial)
    if serial_id.is_serial_address(addr):
        return serial_id.resolve_address_to_tty(addr)
    asrl = re.match(r"^ASRL(/dev/[^:]+)(?:::INSTR)?$", addr, re.IGNORECASE)
    if asrl:
        return asrl.group(1)
    if addr.startswith("/dev/"):
        return addr
    return None


def _is_timeout(exc: Exception) -> bool:
    if pyvisa is None or not isinstance(exc, pyvisa.errors.VisaIOError):
        return False
    return exc.error_code == pyvisa.constants.StatusCode.error_timeout


def _decode_questionable(bits: float) -> list[str]:
    return [name for weight, name in QUESTIONABLE_BITS.items() if int(bits) & weight]


def _parse_number(reply: str, what: str) -> float:
    """The number in a reply such as ``1.200`` or ``1.0A``."""
    match = _NUMBER_RE.search(reply or "")
    if not match:
        raise ELoadBackendError(f"PEL-3000 returned no number for {what}: {reply!r}")
    return float(match.group(0))


class GWInstekPEL3000(ELoadNet):
    """GW Instek PEL-3000 / PEL-3000E electronic load driver."""

    # CW is the DL3021's name for constant power; accept it for the same mode.
    MODE_TO_SCPI = {"CC": "CC", "CV": "CV", "CR": "CR", "CP": "CP", "CW": "CP"}

    _SETPOINT_ACCESSORS = {
        "cc": ("CC", "current"),
        "cv": ("CV", "voltage"),
        "cr": ("CR", "resistance"),
        "cp": ("CP", "power"),
    }

    def __init__(self, net_info, raw_resource=None):
        self.net_info = net_info
        self.address = net_info.get("address")
        if not self.address:
            raise ValueError("No address specified for GW Instek PEL-3000")
        self._rm = None
        self.visa_resource = raw_resource
        self._opened_tty: Optional[str] = None
        self._event_filter_set = False
        self._connecting = False
        self.idn = ""
        if self.visa_resource is None:
            self._connect()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _connect(self) -> None:
        if pyvisa is None:
            raise LibraryMissingError("PyVISA is not installed on this box.")
        tty = _tty_for_address(self.address)
        if not tty:
            raise DeviceNotFoundError(
                f"GW Instek PEL-3000 at {self.address} is not connected: "
                f"no matching /dev/ttyACM* port. Check the USB cable, and that "
                f"the load's interface setting is USB.")
        from lager.util.device_lock import device_lock
        self._connecting = True
        try:
            self._open_and_identify(tty, device_lock)
        finally:
            self._connecting = False

    def _open_and_identify(self, tty: str, device_lock) -> None:
        try:
            self._rm = pyvisa.ResourceManager("@py")
            with device_lock(self.address, timeout=2.0):
                inst = self._rm.open_resource(f"ASRL{tty}::INSTR")
            inst.read_termination = "\n"
            inst.write_termination = "\n"
            inst.timeout = _VISA_TIMEOUT_MS
            self.visa_resource = inst
            self._opened_tty = tty
            self._event_filter_set = False
            # Bytes left in the port by an earlier session would answer *IDN?.
            self._discard_input()
            self.idn = inst.query("*IDN?").strip()
        except pyvisa.errors.VisaIOError as e:
            self.close()
            raise DeviceNotFoundError(
                f"GW Instek PEL-3000 at {tty} did not answer *IDN?: {e}") from e
        except Exception as e:
            self.close()
            raise DeviceNotFoundError(
                f"Failed to open GW Instek PEL-3000 at {tty}: {e}") from e
        if "PEL-30" not in self.idn.upper():
            self.close()
            raise DeviceNotFoundError(
                f"Device at {tty} is not a GW Instek PEL-3000: {self.idn!r}")
        # Errors queued before this session would be blamed on our first write.
        self.errors()

    def _is_connection_alive(self) -> bool:
        """False once the tty this session opened is gone (unplugged or renumbered)."""
        if self._opened_tty:
            return serial_id.port_exists(self._opened_tty)
        return True

    def _discard_input(self) -> None:
        """Drop unread bytes, so a late reply is not read as the next answer."""
        inst = self.visa_resource
        if inst is None or pyvisa is None:
            return
        try:
            inst.flush(pyvisa.constants.BufferOperation.discard_read_buffer)
        except (pyvisa.errors.Error, OSError, NotImplementedError):
            # Best effort: a session that cannot flush fails on its next IO instead.
            return

    def _ensure_open(self) -> None:
        """Open the port, or reopen it when the tty this session opened is gone.

        hardware_service keeps one driver per address and does not check
        ``_is_connection_alive``, so a replugged load is reopened here.
        """
        if self._connecting:
            return  # the error drain at open runs on the session being opened
        if self.visa_resource is not None and self._is_connection_alive():
            return
        self.close()
        self._connect()

    def _io(self, op):
        """Run ``op`` on the open resource; reopen once and retry if the session is stale."""
        self._ensure_open()
        try:
            return op(self.visa_resource)
        except Exception as e:
            if _is_timeout(e):
                # The reply may still arrive; drop it so it does not answer the next query.
                self._discard_input()
                raise
            if not self._opened_tty:
                raise
            # Stale session, e.g. the load was replugged to the same tty number.
            self.close()
            self._connect()
            return op(self.visa_resource)

    def _write(self, command: str) -> None:
        self._io(lambda inst: inst.write(command))

    def _query(self, command: str) -> str:
        return self._io(lambda inst: inst.query(command)).strip()

    def _query_float(self, command: str) -> float:
        return _parse_number(self._query(command), command)

    def _write_checked(self, command: str) -> None:
        """Send a write, then raise if the instrument queued an error for it."""
        self._write(command)
        errors = self.errors()
        if errors:
            raise ELoadBackendError(
                f"PEL-3000 refused {command!r}: {'; '.join(errors)}")

    def errors(self) -> list[str]:
        """Drain the instrument's error queue; an empty list means no errors."""
        found = []
        for _ in range(_MAX_ERROR_DRAIN):
            reply = self._query(":SYSTem:ERRor?")
            code = _NUMBER_RE.match(reply.strip())
            if code is None or int(float(code.group(0))) == 0:
                return found
            found.append(reply)
        return found

    # ------------------------------------------------------------------
    # Mode and setpoints
    # ------------------------------------------------------------------

    def mode(self, mode_type: str | None = None) -> str | None:
        """Set or read the operating mode.

        Reads return the instrument's own name: CC, CR, CV or CP, or CCCV,
        CRCV or CPCV when a +CV mode was chosen on the front panel.
        """
        if mode_type is None:
            return self._query(":MODE?").upper()
        mode_type = mode_type.upper()
        if mode_type not in self.MODE_TO_SCPI:
            raise ValueError(f"Invalid mode: {mode_type}. Must be CC, CV, CR, or CP/CW.")
        target = self.MODE_TO_SCPI[mode_type]
        # A +CV mode (CCCV, CRCV, CPCV) is already in the target base mode;
        # writing :MODE CC would drop the +CV.
        if self.mode()[:2] == target:
            return None
        # By default the load turns its input off on a mode change (the Load Off
        # (Mode) setting), which would drop a load that something relies on.
        if self.input_state() is not False:
            raise ELoadBackendError(
                f"Turn the load input off before changing the mode to {target}: "
                f"a PEL-3000 turns its input off on a mode change.")
        self._write_checked(f":MODE {target}")
        return None

    def set_mode(self, mode):
        self.mode(mode)

    def get_mode(self):
        return self.mode()

    def current(self, value: float | None = None) -> float | None:
        """Set or read the CC setpoint in amps (the current range's A value)."""
        if value is None:
            return self._query_float(":CURRent:VA?")
        if value < 0:
            raise ValueError("Current must be non-negative")
        self._write_checked(f":CURRent:VA {value}")
        return None

    def set_current(self, current):
        self.current(current)

    def get_current(self):
        return self.current()

    def voltage(self, value: float | None = None) -> float | None:
        """Set or read the CV setpoint in volts."""
        if value is None:
            return self._query_float(":VOLTage:VA?")
        if value < 0:
            raise ValueError("Voltage must be non-negative")
        self._write_checked(f":VOLTage:VA {value}")
        return None

    def set_voltage(self, voltage):
        self.voltage(voltage)

    def get_voltage(self):
        return self.voltage()

    def _cr_in_ohms(self) -> bool:
        # In MHO units the CR setpoint is a conductance in mS, under :CONDuctance.
        return self._query(":CRUNit?").upper() != "MHO"

    def resistance(self, value: float | None = None) -> float | None:
        """Set or read the CR setpoint in ohms, whichever CR unit the panel shows."""
        ohms = self._cr_in_ohms()
        if value is None:
            if ohms:
                return self._query_float(":RESistance:VA?")
            millisiemens = self._query_float(":CONDuctance:VA?")
            return float("inf") if millisiemens == 0 else 1000.0 / millisiemens
        if value <= 0:
            raise ValueError("Resistance must be positive")
        if ohms:
            self._write_checked(f":RESistance:VA {value}")
        else:
            self._write_checked(f":CONDuctance:VA {1000.0 / value}")
        # Out of range, the load does not queue an error: it sets CR to open.
        applied = self.resistance()
        if applied >= _OVERFLOW:
            raise ELoadBackendError(
                f"PEL-3000 could not set CR to {value} Ω: it is outside the CR range for "
                f"the present voltage range, so the load set CR to open (it draws no current).")
        return None

    def set_resistance(self, resistance):
        self.resistance(resistance)

    def get_resistance(self):
        return self.resistance()

    def power(self, value: float | None = None) -> float | None:
        """Set or read the CP setpoint in watts."""
        if value is None:
            return self._query_float(":POWer:VA?")
        if value < 0:
            raise ValueError("Power must be non-negative")
        self._write_checked(f":POWer:VA {value}")
        return None

    def set_power(self, power):
        self.power(power)

    def get_power(self):
        return self.power()

    def von(self, value: float | None = None) -> float | None:
        """Set or read Von, the input voltage at which the load starts to sink."""
        if value is None:
            return self._parse_von()[1]
        if value < 0:
            raise ValueError("Von must be non-negative")
        self._write_checked(f":VON {value}")
        return None

    def von_latch(self, enabled: bool | None = None) -> bool | None:
        """Set or read the Von latch.

        With the latch on, the load keeps sinking after the input falls back
        below Von; with it off, it stops.
        """
        if enabled is None:
            return self._parse_von()[0]
        self._write_checked(":VON LON" if enabled else ":VON LOFF")
        return None

    def _parse_von(self) -> tuple[bool | None, float]:
        reply = self._query(":VON?")
        match = _VON_RE.search(reply)
        if not match:
            raise ELoadBackendError(f"PEL-3000 returned an unexpected Von reply: {reply!r}")
        return parse_on_off(match.group(1)), _parse_number(match.group(2), ":VON?")

    def current_range(self, value: str | None = None) -> str | None:
        """Set or read the current range: High or Low (older PEL-3000 models add Mid).

        The CC, CR and CP setpoints are kept per range, so a range change brings
        back whatever setpoint that range last had. The input must be off.
        """
        if value is None:
            return self._query(":CRANge?")
        name = str(value).strip().upper()
        if name not in CURRENT_RANGES:
            raise ValueError(f"Invalid current range: {value}. Must be HIGH or LOW.")
        if self.input_state() is not False:
            raise ELoadBackendError(
                "Turn the load input off before changing the current range: "
                "each range keeps its own setpoint.")
        self._write_checked(f":CRANge {CURRENT_RANGES[name]}")
        return None

    # ------------------------------------------------------------------
    # Input and measurements
    # ------------------------------------------------------------------

    def enable(self) -> None:
        """Turn the load input on."""
        self._write_checked(":INPut ON")

    def disable(self) -> None:
        """Turn the load input off."""
        self._write_checked(":INPut OFF")

    def get_input_state(self) -> bool:
        """Input state; an unrecognised reply is False."""
        return self.input_state() is True

    def input_state(self):
        """Input state as True, False, or None for a reply that is neither."""
        return parse_on_off(self._query(":INPut?"))

    def measured_voltage(self) -> float:
        return self._query_float(":MEASure:VOLTage?")

    def measured_current(self) -> float:
        return self._query_float(":MEASure:CURRent?")

    def measured_power(self) -> float:
        return self._query_float(":MEASure:POWer?")

    def protection_status(self) -> list[str]:
        """Active protection and fault conditions, e.g. ``["OV"]``; empty when clear.

        Read from the Questionable Status Condition register, so a condition
        is listed only while it lasts.
        """
        return _decode_questionable(self._query_float(":STATus:QUEStionable:CONDition?"))

    def tripped_since_last_read(self) -> list[str]:
        """Protection conditions that occurred since the last read, even if they have cleared.

        Read from the Questionable Status Event register, which the read clears.
        """
        if not self._event_filter_set:
            # Latch every condition as it starts.
            self._write_checked(f":STATus:QUEStionable:PTRansition {sum(QUESTIONABLE_BITS)}")
            self._event_filter_set = True
        return _decode_questionable(self._query_float(":STATus:QUEStionable:EVENt?"))

    # ------------------------------------------------------------------
    # Composite methods for the hardware_service (/invoke) path. Each
    # bundles a whole transaction into one call, so it runs under one
    # per-address lock (see rigol_dl3021.py).
    # ------------------------------------------------------------------

    def apply_setpoint(self, kind: str, value: float) -> float:
        """Set the mode for `kind` (cc/cv/cr/cp) and its setpoint.

        Returns the setpoint the instrument reports afterwards.
        """
        kind = (kind or "").lower()
        if kind not in self._SETPOINT_ACCESSORS:
            raise ValueError(f"Invalid eload mode '{kind}'. Must be cc, cv, cr, or cp.")
        mode_type, accessor = self._SETPOINT_ACCESSORS[kind]
        self.mode(mode_type)
        getattr(self, accessor)(float(value))
        return float(getattr(self, accessor)())

    def read_setpoint(self, kind: str) -> float:
        """Read the setpoint for `kind` (cc/cv/cr/cp)."""
        kind = (kind or "").lower()
        if kind not in self._SETPOINT_ACCESSORS:
            raise ValueError(f"Invalid eload mode '{kind}'. Must be cc, cv, cr, or cp.")
        _, accessor = self._SETPOINT_ACCESSORS[kind]
        return float(getattr(self, accessor)())

    def apply_current_range(self, value: str) -> dict:
        """Change the current range; return the new range and its CC setpoint."""
        self.current_range(value)
        return self.read_current_range()

    def read_current_range(self) -> dict:
        """The current range and the CC setpoint it holds."""
        return {"current_range": self.current_range(), "current_setting": self.current()}

    def apply_von(self, value: float | None = None, latch: bool | None = None) -> dict:
        """Set Von and/or its latch; return both as the load reports them."""
        if value is not None:
            self.von(float(value))
        if latch is not None:
            self.von_latch(bool(latch))
        return self.read_von()

    def read_von(self) -> dict:
        latch, von = self._parse_von()
        return {"von": von, "von_latch": latch}

    def trip_status(self) -> dict:
        """One cheap poll for a test that relies on the load staying on.

        ``tripped`` lists the protection conditions latched since the previous
        poll (the read clears them), so a trip that turned the input off is
        named even after its condition has cleared.
        """
        return {
            "input_enabled": self.input_state(),
            "protection": self.protection_status(),
            "tripped": self.tripped_since_last_read(),
            "measured_current": self.measured_current(),
            "measured_voltage": self.measured_voltage(),
        }

    def get_state_dict(self) -> dict:
        """Load state as a JSON-serializable dict (the /net/command `state` value)."""
        mode = self.mode()
        latch, von = self._parse_von()
        state = {
            "mode": mode,
            "input_enabled": self.input_state(),
            "measured_voltage": self.measured_voltage(),
            "measured_current": self.measured_current(),
            "measured_power": self.measured_power(),
            "von": von,
            "von_latch": latch,
            "current_range": self.current_range(),
            "protection": self.protection_status(),
        }
        base_mode = mode[:2]
        if base_mode == "CC":
            state["current_setting"] = self.current()
        elif base_mode == "CV":
            state["voltage_setting"] = self.voltage()
        elif base_mode == "CR":
            state["resistance_setting"] = self.resistance()
        elif base_mode == "CP":
            state["power_setting"] = self.power()
        return state

    def print_state(self) -> dict:
        state = self.get_state_dict()
        enabled = {True: "Enabled", False: "Disabled"}.get(state["input_enabled"], "Unknown")
        lines = [
            "Electronic Load State:",
            f"  Mode: {state['mode']}",
            f"  Input: {enabled}",
            f"  Measured Voltage: {state['measured_voltage']:.3f} V",
            f"  Measured Current: {state['measured_current']:.3f} A",
            f"  Measured Power: {state['measured_power']:.3f} W",
        ]
        for key, label, unit in (("current_setting", "Current Setting", "A"),
                                 ("voltage_setting", "Voltage Setting", "V"),
                                 ("resistance_setting", "Resistance Setting", "Ω"),
                                 ("power_setting", "Power Setting", "W")):
            if key in state:
                lines.append(f"  {label}: {state[key]:.3f} {unit}")
        lines.append(f"  Von: {state['von']:.3f} V")
        lines.append(f"  Protection: {', '.join(state['protection']) or 'None'}")
        for line in lines:
            print(f"{GREEN}{line}{RESET}")
        return state

    def close(self) -> None:
        """Close the serial session and release resources."""
        for obj in (getattr(self, "visa_resource", None), getattr(self, "_rm", None)):
            if obj is None:
                continue
            try:
                obj.close()
            except Exception:
                pass
        self.visa_resource = None
        self._rm = None

    def __del__(self):
        self.close()


def create_device(net_info, raw_resource=None):
    """Factory for hardware_service."""
    return GWInstekPEL3000(net_info, raw_resource=raw_resource)
