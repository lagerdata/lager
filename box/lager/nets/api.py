# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The typed public API of each net type: what ``Net.get`` returns.

``Net.get(name, type=NetType.X)`` returns a different class for each
instrument family: a ``Net`` that forwards to a per-instrument mapper for
supplies, batteries, loads and scopes, and a driver or wrapper object for the
rest. Each protocol below is the part of that surface every family of the type
provides, so a script typed against it runs on any instrument of the type.

These are ``typing.Protocol`` classes, used for type hints only: nothing
subclasses them, and ``Net.get`` keeps returning the same objects it always
did. They are the source of truth for the generated stubs (``lager-stubs``)
and for the generated method tables in the Python reference, the bundled
skill's ``python-api.md`` and the MCP ``api_reference``. Each method's
docstring is its first line there, so keep it to one short sentence.

Names that are not here keep working: this lists what to use, not everything
an instrument answers to.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Pattern, Protocol, Sequence, Tuple, Union

__all__ = [
    "ConsoleMatch",
    "ConsoleLine",
    "UARTConsole",
    "PowerSupplyNet",
    "BatteryNet",
    "ELoadNet",
    "SolarNet",
    "AnalogNet",
    "LogicNet",
    "GPIONet",
    "ADCNet",
    "DACNet",
    "DebugNet",
    "UARTNet",
    "SPINet",
    "I2CNet",
    "UsbNet",
    "ThermocoupleNet",
    "WattMeterNet",
    "EnergyAnalyzerNet",
    "DMMNet",
    "BleSnifferNet",
    "AudioNet",
    "WebcamNet",
    "HsmNet",
    "IdNet",
    "RotationNet",
    "WifiNet",
    "RouterNet",
    "ActuateNet",
    "ArmNet",
]

#: A console position: a cursor (int >= 0), seconds ago (negative number),
#: ``'now'``, ``'-30s'``-style text, or None (everything held).
Since = Union[None, int, float, str]


# ------------------------------- power ---------------------------------

class PowerSupplyNet(Protocol):
    """A power-supply channel: ``Net.get(name, type=NetType.PowerSupply)``."""

    name: str

    def set_voltage(self, voltage: float) -> None:
        """Set the output voltage setpoint (V)."""
        ...

    def set_current(self, current: float) -> None:
        """Set the current limit (A)."""
        ...

    def enable(self) -> None:
        """Turn the output on."""
        ...

    def disable(self) -> None:
        """Turn the output off."""
        ...

    def voltage(self) -> float:
        """Read the output voltage (V); measured, except on a Keithley with the output off, where it is the setpoint."""
        ...

    def current(self) -> float:
        """Read the output current (A); measured, except on a Keithley with the output off, where it is the limit."""
        ...

    def power(self) -> float:
        """Read the measured output power (W)."""
        ...

    def voltage_setpoint(self) -> float:
        """Read the programmed voltage setpoint (V), not a measurement."""
        ...

    def current_setpoint(self) -> float:
        """Read the programmed current limit (A), not a measurement."""
        ...

    def state(self) -> Dict[str, Any]:
        """Read the output state: enabled, setpoints, measurements and protection."""
        ...

    def set_ovp(self, voltage: float) -> None:
        """Set the over-voltage protection limit (V) and turn it on."""
        ...

    def set_ocp(self, current: float) -> None:
        """Set the over-current protection limit (A) and turn it on."""
        ...

    def get_ovp_limit(self) -> float:
        """Read the over-voltage protection limit (V)."""
        ...

    def get_ocp_limit(self) -> float:
        """Read the over-current protection limit (A)."""
        ...

    def is_ovp(self) -> bool:
        """True when over-voltage protection has tripped."""
        ...

    def is_ocp(self) -> bool:
        """True when over-current protection has tripped."""
        ...

    def clear_ovp(self) -> None:
        """Clear an over-voltage protection trip."""
        ...

    def clear_ocp(self) -> None:
        """Clear an over-current protection trip."""
        ...


class BatteryNet(Protocol):
    """A battery-simulator channel: ``Net.get(name, type=NetType.Battery)``."""

    name: str

    def set_mode_battery(self) -> None:
        """Put the instrument in battery-simulator mode."""
        ...

    def enable(self) -> None:
        """Turn the simulator output on."""
        ...

    def disable(self) -> None:
        """Turn the simulator output off."""
        ...

    def soc(self, value: Optional[float] = None) -> Optional[float]:
        """Set the state of charge (0-100 %); with no value, read it."""
        ...

    def voc(self, value: Optional[float] = None) -> Optional[float]:
        """Set the open-circuit voltage (V); with no value, read it."""
        ...

    def voltage_full(self, value: Optional[float] = None) -> Optional[float]:
        """Set the fully charged voltage (V); with no value, read it."""
        ...

    def voltage_empty(self, value: Optional[float] = None) -> Optional[float]:
        """Set the fully discharged voltage (V); with no value, read it."""
        ...

    def capacity(self, value: Optional[float] = None) -> Optional[float]:
        """Set the capacity (Ah); with no value, read it."""
        ...

    def current_limit(self, value: Optional[float] = None) -> Optional[float]:
        """Set the current limit (A); with no value, read it."""
        ...

    def ovp(self, value: Optional[float] = None) -> Optional[float]:
        """Set the over-voltage protection limit (V); with no value, read it."""
        ...

    def ocp(self, value: Optional[float] = None) -> Optional[float]:
        """Set the over-current protection limit (A); with no value, read it."""
        ...

    def clear_ovp(self) -> None:
        """Clear an over-voltage protection trip."""
        ...

    def clear_ocp(self) -> None:
        """Clear an over-current protection trip."""
        ...

    def mode(self, mode_type: Optional[str] = None) -> Optional[str]:
        """Set the simulation mode ('static' or 'dynamic'); with no value, read it."""
        ...

    def model(self, partnumber: Optional[str] = None) -> Optional[str]:
        """Select the battery model by slot or name; with no value, read it."""
        ...

    def terminal_voltage(self) -> float:
        """Read the measured terminal voltage (V)."""
        ...

    def current(self) -> float:
        """Read the measured current (A); use current_limit() to set the limit."""
        ...

    def esr(self, value: Optional[float] = None) -> Optional[float]:
        """Read the live series resistance (ohm); with a value, set the series-resistance offset."""
        ...

    def print_state(self) -> Dict[str, Any]:
        """Print the simulator state and return it."""
        ...


class ELoadNet(Protocol):
    """An electronic-load channel: ``Net.get(name, type=NetType.ELoad)``."""

    name: str

    def enable(self) -> None:
        """Turn the load input on."""
        ...

    def disable(self) -> None:
        """Turn the load input off."""
        ...

    def mode(self, mode_type: Optional[str] = None) -> Any:
        """Set the load mode ('CC', 'CV', 'CR' or 'CP'); with no value, read it."""
        ...

    def current(self, value: Optional[float] = None) -> Optional[float]:
        """Set the constant-current setpoint (A); with no value, read the setpoint."""
        ...

    def voltage(self, value: Optional[float] = None) -> Optional[float]:
        """Set the constant-voltage setpoint (V); with no value, read the setpoint."""
        ...

    def resistance(self, value: Optional[float] = None) -> Optional[float]:
        """Set the constant-resistance setpoint (ohm); with no value, read the setpoint."""
        ...

    def power(self, value: Optional[float] = None) -> Optional[float]:
        """Set the constant-power setpoint (W); with no value, read the setpoint."""
        ...

    def measured_voltage(self) -> float:
        """Read the measured input voltage (V)."""
        ...

    def measured_current(self) -> float:
        """Read the measured input current (A)."""
        ...

    def measured_power(self) -> float:
        """Read the measured input power (W)."""
        ...

    def print_state(self) -> Any:
        """Print the load state and return it."""
        ...


class SolarNet(Protocol):
    """A photovoltaic simulator: ``Net.get(name, type=NetType.Solar)``."""

    def enable(self) -> None:
        """Connect and start photovoltaic simulation mode."""
        ...

    def disable(self) -> None:
        """Stop the simulation and disconnect."""
        ...

    def irradiance(self, value: Optional[float] = None) -> Optional[float]:
        """Set the irradiance (W/m^2) when given; return the irradiance."""
        ...

    def resistance(self, value: Optional[float] = None) -> Optional[float]:
        """Set the dynamic panel resistance (ohm) when given; return it."""
        ...

    def mpp_current(self) -> Optional[float]:
        """Read the current at the maximum power point (A)."""
        ...

    def mpp_voltage(self) -> Optional[float]:
        """Read the voltage at the maximum power point (V)."""
        ...

    def temperature(self) -> Optional[float]:
        """Read the simulated cell temperature (C)."""
        ...

    def voc(self) -> Optional[float]:
        """Read the open-circuit voltage (V)."""
        ...


# ------------------------------ scopes ---------------------------------

class AnalogNet(Protocol):
    """An oscilloscope channel: ``Net.get(name, type=NetType.Analog)``."""

    name: str
    #: Measurements on this channel, such as ``measurement.frequency()``.
    measurement: Any
    #: Trigger configuration for this channel.
    trigger_settings: Any

    def enable(self) -> None:
        """Turn the channel on."""
        ...

    def disable(self) -> None:
        """Turn the channel off."""
        ...

    def autoscale(self) -> Any:
        """Autoscale the scope to the signal."""
        ...

    def start_capture(self) -> Any:
        """Start continuous acquisition."""
        ...

    def start_single_capture(self) -> Any:
        """Arm a single acquisition."""
        ...

    def stop_capture(self) -> Any:
        """Stop acquisition."""
        ...

    def force_trigger(self) -> Any:
        """Force a trigger now."""
        ...

    def capture(self, timeout: Optional[float] = None) -> Any:
        """Capture one waveform and return it."""
        ...

    def stream_frames(self, count: int = 1, timeout: Optional[float] = None) -> Any:
        """Read ``count`` frames from the streaming capture."""
        ...

    def stream_capture(self, output: Any = None, duration: float = 1.0,
                       samples: Optional[int] = None, timeout: Optional[float] = None) -> Any:
        """Stream ``duration`` seconds (or ``samples`` samples) of the channel."""
        ...

    def close_capture_connection(self) -> Any:
        """Close the streaming capture connection."""
        ...


class LogicNet(Protocol):
    """A logic-analyzer channel: ``Net.get(name, type=NetType.Logic)``."""

    name: str
    #: Measurements on this channel.
    measurement: Any
    #: Trigger configuration for this channel.
    trigger_settings: Any

    def enable(self) -> None:
        """Turn the channel on."""
        ...

    def disable(self) -> None:
        """Turn the channel off."""
        ...

    def start_capture(self) -> Any:
        """Start continuous acquisition."""
        ...

    def start_single_capture(self) -> Any:
        """Arm a single acquisition."""
        ...

    def stop_capture(self) -> Any:
        """Stop acquisition."""
        ...

    def force_trigger(self) -> Any:
        """Force a trigger now."""
        ...

    def set_signal_threshold(self, voltage: float) -> Any:
        """Set the logic threshold (V)."""
        ...

    def display_position(self, position: Any) -> Any:
        """Move the channel on the display."""
        ...


# -------------------------------- I/O ----------------------------------

class GPIONet(Protocol):
    """A GPIO pin: ``Net.get(name, type=NetType.GPIO)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    @property
    def pin(self) -> Any:
        """The hardware pin identifier."""
        ...

    def input(self) -> int:
        """Read the pin level (0 or 1)."""
        ...

    def output(self, level: Union[int, str]) -> None:
        """Drive the pin: 0/1, or 'low'/'high'."""
        ...

    def wait_for_level(self, level: int, timeout: Optional[float] = None) -> float:
        """Block until the pin reaches ``level``; return the seconds it took."""
        ...


class ADCNet(Protocol):
    """An analog input: ``Net.get(name, type=NetType.ADC)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    @property
    def pin(self) -> Any:
        """The hardware pin identifier."""
        ...

    def input(self) -> float:
        """Read the input voltage (V)."""
        ...


class DACNet(Protocol):
    """An analog output: ``Net.get(name, type=NetType.DAC)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    @property
    def pin(self) -> Any:
        """The hardware pin identifier."""
        ...

    def output(self, voltage: float) -> None:
        """Set the output voltage (V)."""
        ...

    def get_voltage(self) -> float:
        """Read the output voltage (V)."""
        ...


# ------------------------------- debug ---------------------------------

class DebugNet(Protocol):
    """A debug probe on the DUT: ``Net.get(name, type=NetType.Debug)``."""

    name: str

    def connect(self, speed: Any = None, transport: Optional[str] = None, *,
                force: bool = False, ignore_if_connected: bool = False) -> Dict[str, Any]:
        """Start the gdbserver for this probe and return its status."""
        ...

    def disconnect(self) -> Dict[str, Any]:
        """Stop the gdbserver for this probe."""
        ...

    def status(self) -> Dict[str, Any]:
        """Read the connection status."""
        ...

    def flash(self, firmware_path: str, flash_address: Optional[int] = None) -> str:
        """Flash a .hex, .elf or .bin file; return the probe's output."""
        ...

    def erase(self, start: Optional[int] = None, length: Optional[int] = None) -> str:
        """Erase flash (all of it by default); return the probe's output."""
        ...

    def reset(self, halt: bool = False) -> str:
        """Reset the DUT, optionally leaving it halted; return the probe's output."""
        ...

    def halt(self) -> Any:
        """Halt the target where it is."""
        ...

    def read_memory(self, address: int, length: int) -> Any:
        """Read ``length`` bytes of target memory at ``address``."""
        ...

    def rtt(self, channel: int = 0, search_addr: Optional[int] = None,
            search_size: Optional[int] = None, chunk_size: Optional[int] = None) -> Any:
        """Open an RTT session (a context manager with ``read_some(timeout=)``)."""
        ...

    def rtt_defmt(self, elf: str, channel: int = 0, search_addr: Optional[int] = None,
                  search_size: Optional[int] = None, chunk_size: Optional[int] = None) -> Any:
        """Open an RTT session that decodes defmt frames against ``elf``."""
        ...

    def session(self, *, speed: Any = None, transport: Optional[str] = None,
                connect: bool = True) -> Any:
        """Own the probe for a ``with`` block (connect on entry, disconnect on exit)."""
        ...


# ---------------------------- serial buses -----------------------------

class ConsoleLine(Protocol):
    """One line of console capture."""

    seq: int
    t: float
    text: str
    partial: bool


class ConsoleMatch(Protocol):
    """What ``UARTConsole.expect`` returns: the matching line and a ``re`` match."""

    line: Any
    lines: List[Any]

    def group(self, *args: Any) -> Any:
        """Same as ``re.Match.group``."""
        ...

    def groups(self) -> Tuple[Any, ...]:
        """Same as ``re.Match.groups``."""
        ...

    def groupdict(self) -> Dict[str, Any]:
        """Same as ``re.Match.groupdict``."""
        ...


class UARTConsole(Protocol):
    """A UART net's shared console capture: ``Net.get(...).console``."""

    def lines(self, since: Since = None, *, timeout: float = 0.0,
              max_lines: Optional[int] = None) -> List[Any]:
        """Return the buffered lines from ``since`` on."""
        ...

    def read_new(self, timeout: float = 0.0) -> List[Any]:
        """Return the lines after the cursor."""
        ...

    def expect(self, pattern: Union[str, Pattern[str]], timeout: float = 10.0,
               since: Since = None) -> Any:
        """Wait for a line matching ``pattern``; raise ConsoleTimeout if none comes."""
        ...

    def send(self, text: str) -> int:
        """Write one command line to the device."""
        ...

    def write(self, data: Union[str, bytes], *, newline: bool = False) -> int:
        """Write to the device."""
        ...

    def mark(self) -> int:
        """Move the cursor to now and return it."""
        ...

    def status(self) -> Dict[str, Any]:
        """Read the capture's state and buffer stats."""
        ...

    def release(self) -> bool:
        """Give up the write lease now."""
        ...


class UARTNet(Protocol):
    """A UART: ``Net.get(name, type=NetType.UART)``."""

    name: str

    @property
    def console(self) -> UARTConsole:
        """This net's shared console capture: read it, wait on it, write to it."""
        ...

    def connect(self, **overrides: Any) -> Any:
        """Open the port with pyserial and return the ``serial.Serial``."""
        ...

    def get_path(self) -> str:
        """Read the device path."""
        ...

    def get_baudrate(self) -> int:
        """Read the configured baud rate."""
        ...

    def get_config(self) -> Dict[str, Any]:
        """Read the raw net configuration."""
        ...


class SPINet(Protocol):
    """An SPI bus: ``Net.get(name, type=NetType.SPI)``."""

    name: str

    def config(self, mode: Optional[int] = None, bit_order: Optional[str] = None,
               frequency_hz: Optional[int] = None, word_size: Optional[int] = None,
               cs_active: Optional[str] = None, cs_mode: Optional[str] = None) -> None:
        """Configure the bus."""
        ...

    def read(self, n_words: int, fill: int = 0xFF, keep_cs: bool = False,
             output_format: str = 'list') -> List[int]:
        """Read ``n_words`` words, clocking out ``fill``."""
        ...

    def write(self, data: List[int], keep_cs: bool = False) -> None:
        """Write words, discarding what comes back."""
        ...

    def read_write(self, data: List[int], keep_cs: bool = False,
                   output_format: str = 'list') -> List[int]:
        """Full-duplex transfer: write ``data`` and return what was read."""
        ...

    def transfer(self, n_words: int, data: Optional[List[int]] = None, fill: int = 0xFF,
                 keep_cs: bool = False, output_format: str = 'list') -> List[int]:
        """Transfer ``n_words`` words, padding or truncating ``data``."""
        ...

    def get_config(self) -> Dict[str, Any]:
        """Read the raw net configuration."""
        ...


class I2CNet(Protocol):
    """An I2C bus: ``Net.get(name, type=NetType.I2C)``."""

    name: str

    def config(self, frequency_hz: Optional[int] = None, pull_ups: Optional[bool] = None) -> None:
        """Configure the bus."""
        ...

    def scan(self, start_addr: int = 0x08, end_addr: int = 0x77) -> List[int]:
        """Return the addresses that answer."""
        ...

    def read(self, address: int, num_bytes: int, output_format: str = 'list',
             overrides: Optional[Dict[str, Any]] = None) -> List[int]:
        """Read bytes from a device."""
        ...

    def write(self, address: int, data: List[int],
              overrides: Optional[Dict[str, Any]] = None) -> None:
        """Write bytes to a device."""
        ...

    def write_read(self, address: int, data: List[int], num_bytes: int,
                   output_format: str = 'list',
                   overrides: Optional[Dict[str, Any]] = None) -> List[int]:
        """Write, then read, in one transaction (repeated start)."""
        ...

    def get_config(self) -> Dict[str, Any]:
        """Read the raw net configuration."""
        ...


# ----------------------------- automation ------------------------------

class UsbNet(Protocol):
    """A switchable USB port: ``Net.get(name, type=NetType.Usb)``."""

    name: str

    def enable(self) -> None:
        """Power the port on."""
        ...

    def disable(self) -> None:
        """Power the port off."""
        ...

    def toggle(self) -> bool:
        """Toggle the port's power; return the new state."""
        ...

    def cycle(self, off_time: Optional[float] = None) -> Any:
        """Power-cycle the port: off, wait, on."""
        ...

    def state(self) -> bool:
        """Read whether the port is powered, without changing it."""
        ...

    def recover(self) -> Any:
        """Restore power after an interrupted operation left the port off."""
        ...

    def get_config(self) -> Dict[str, Any]:
        """Read the raw net configuration."""
        ...


class AudioNet(Protocol):
    """A microphone: ``Net.get(name, type=NetType.Audio)``."""

    name: str

    def level(self, duration: float = 1.0, band: Optional[Tuple[float, float]] = None) -> Dict[str, Any]:
        """Listen for ``duration`` seconds and report the levels (dBFS)."""
        ...

    def noise_floor(self, duration: float = 1.0, band: Optional[Tuple[float, float]] = None) -> float:
        """Read the idle detection level (dBFS), for use as a baseline."""
        ...

    def is_sound_present(self, duration: float = 1.0, band: Optional[Tuple[float, float]] = None,
                         threshold_dbfs: Optional[float] = None, baseline_dbfs: Optional[float] = None,
                         margin_db: Optional[float] = None) -> bool:
        """Whether the level over ``duration`` seconds beats the threshold."""
        ...

    def detect(self, duration: float = 1.0, band: Optional[Tuple[float, float]] = None,
               threshold_dbfs: Optional[float] = None, baseline_dbfs: Optional[float] = None,
               margin_db: Optional[float] = None) -> Dict[str, Any]:
        """Like is_sound_present(), and return the measurement too."""
        ...

    def wait_for_sound(self, timeout: float = 5.0, band: Optional[Tuple[float, float]] = None,
                       threshold_dbfs: Optional[float] = None, baseline_dbfs: Optional[float] = None,
                       margin_db: Optional[float] = None) -> Optional[float]:
        """Listen until the level beats the threshold; return when, or None."""
        ...

    def wait_for_silence(self, timeout: float = 5.0, band: Optional[Tuple[float, float]] = None,
                         threshold_dbfs: Optional[float] = None, baseline_dbfs: Optional[float] = None,
                         margin_db: Optional[float] = None) -> Optional[float]:
        """Listen until the level drops to the threshold; return when, or None."""
        ...

    def record(self, duration: float = 3.0, path: Optional[str] = None) -> str:
        """Record ``duration`` seconds to a WAV file and return its path."""
        ...


class WebcamNet(Protocol):
    """A camera: ``Net.get(name, type=NetType.Webcam)``."""

    name: str

    def snapshot(self, raw: bool = False) -> bytes:
        """Return one JPEG frame from the running stream."""
        ...

    def frame(self, raw: bool = True) -> Any:
        """Return one frame from the running stream, decoded for analysis."""
        ...

    def record(self, duration: float = 5.0, path: Optional[str] = None) -> str:
        """Record ``duration`` seconds to an .mp4 file and return its path."""
        ...

    def start(self, box_ip: str) -> Dict[str, Any]:
        """Start the stream."""
        ...

    def stop(self) -> bool:
        """Stop the stream."""
        ...

    def is_active(self) -> bool:
        """Whether the stream is running."""
        ...

    def controls(self) -> Dict[str, Dict[str, Any]]:
        """Read the image controls, each with its value and range."""
        ...

    def set_control(self, name: str, value: Any) -> bool:
        """Set one image control and keep it for this net."""
        ...

    def lock_controls(self, **overrides: Any) -> Dict[str, Any]:
        """Fix every image control, for frame-to-frame comparisons."""
        ...

    def view(self) -> Dict[str, Any]:
        """Read the stream's zoom, pan and orientation."""
        ...

    def set_view(self, **changes: Any) -> Dict[str, Any]:
        """Change the stream's zoom, pan and orientation."""
        ...

    def get_config(self) -> Dict[str, Any]:
        """Read the raw net configuration."""
        ...


class ArmNet(Protocol):
    """A robot arm: ``Net.get(name, type=NetType.Arm)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def position(self) -> Tuple[float, float, float]:
        """Read the arm's (x, y, z) position (mm)."""
        ...

    def move_to(self, x: float, y: float, z: float, *, timeout: float = 15.0) -> None:
        """Move to (x, y, z) and return when the arm is there."""
        ...

    def move_relative(self, dx: float = 0.0, dy: float = 0.0, dz: float = 0.0, *,
                      timeout: float = 15.0) -> Tuple[float, float, float]:
        """Move by (dx, dy, dz); return the new position."""
        ...

    def go_home(self, timeout: float = 20.0) -> None:
        """Move to the home position."""
        ...

    def enable_motor(self) -> None:
        """Energize the motors, holding position under load."""
        ...

    def disable_motor(self) -> None:
        """Release the motors so the arm can be moved by hand."""
        ...

    def close(self) -> None:
        """Release the serial port."""
        ...


class ActuateNet(Protocol):
    """A linear actuator: ``Net.get(name, type=NetType.Actuate)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def actuate(self) -> Any:
        """Run one actuation."""
        ...


class RotationNet(Protocol):
    """A rotary encoder: ``Net.get(name, type=NetType.Rotation)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def read(self) -> Any:
        """Read the encoder."""
        ...


# ---------------------------- measurement ------------------------------

class ThermocoupleNet(Protocol):
    """A thermocouple: ``Net.get(name, type=NetType.Thermocouple)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def read(self) -> float:
        """Read the temperature (C)."""
        ...

    def close(self) -> None:
        """Release the sensor."""
        ...


class WattMeterNet(Protocol):
    """A power meter: ``Net.get(name, type=NetType.WattMeter)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def read(self, duration: float = 0.1) -> float:
        """Read the power (W), averaged over ``duration`` seconds."""
        ...

    def read_current(self, duration: float = 0.1) -> float:
        """Read the current (A)."""
        ...

    def read_voltage(self, duration: float = 0.1) -> float:
        """Read the voltage (V)."""
        ...

    def read_all(self, duration: float = 0.1) -> Dict[str, float]:
        """Read current, voltage and power in one go."""
        ...

    def close(self) -> None:
        """Release the meter."""
        ...


class EnergyAnalyzerNet(Protocol):
    """An energy analyzer: ``Net.get(name, type=NetType.EnergyAnalyzer)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def read_energy(self, duration: float) -> Dict[str, Any]:
        """Integrate current and power over ``duration`` seconds."""
        ...

    def read_stats(self, duration: float) -> Dict[str, Any]:
        """Return mean/min/max/std of current, voltage and power over ``duration`` seconds."""
        ...

    def close(self) -> None:
        """Release the analyzer."""
        ...


class DMMNet(Protocol):
    """A bench multimeter: ``Net.get(name, type=NetType.DMM)``."""

    name: str

    def measure(self, function: str, range: Union[float, str, None] = None,
                nplc: Optional[float] = None, sensor: Optional[str] = None) -> Optional[float]:
        """Take one reading of ``function`` ('vdc', 'idc', 'res', ...)."""
        ...

    def identify(self) -> str:
        """Return the meter's ``*IDN?`` reply."""
        ...

    def errors(self) -> List[str]:
        """Drain the meter's error queue."""
        ...


class BleSnifferNet(Protocol):
    """A Bluetooth LE sniffer: ``Net.get(name, type=NetType.BleSniffer)``."""

    name: str

    def scan(self, duration: float = 5.0, address: Optional[str] = None,
             channels: Optional[Sequence[int]] = None) -> Dict[str, Any]:
        """List the devices heard advertising and what they advertised."""
        ...

    def rssi(self, duration: float = 10.0, address: Optional[str] = None,
             channels: Optional[Sequence[int]] = None) -> Dict[str, Any]:
        """Measure the RSSI of each advertising device."""
        ...

    def capture(self, duration: float = 10.0, follow: Optional[str] = None) -> Dict[str, Any]:
        """Capture Bluetooth LE traffic to a pcap file."""
        ...

    def status(self) -> Dict[str, Any]:
        """Report the device port and lock state."""
        ...


# ------------------------------ network --------------------------------

class WifiNet(Protocol):
    """The DUT's internet access through the bench router: ``NetType.Wifi``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def enable(self) -> Any:
        """Restore the DUT's internet access."""
        ...

    def disable(self) -> Any:
        """Cut the DUT's internet access, leaving it associated."""
        ...


class RouterNet(Protocol):
    """A bench router: ``Net.get(name, type=NetType.Router)``."""

    def connect(self) -> Any:
        """Check the router answers."""
        ...

    def block_internet(self) -> Any:
        """Drop all forwarded traffic."""
        ...

    def block_dns(self) -> Any:
        """Drop DNS traffic."""
        ...

    def block_port(self, port: int, protocol: str = 'tcp') -> Any:
        """Drop forwarded traffic to one port."""
        ...

    def remove_firewall_rules(self) -> Any:
        """Remove the firewall rules tests added."""
        ...

    def add_bandwidth_limit(self, target: str, max_limit: str, name: Optional[str] = None) -> Any:
        """Limit bandwidth for a target IP or subnet."""
        ...

    def remove_bandwidth_limits(self) -> Any:
        """Remove the bandwidth limits tests added."""
        ...

    def get_wireless_clients(self) -> Any:
        """List the connected wireless clients."""
        ...

    def is_client_connected(self, mac_address: Optional[str] = None) -> Any:
        """Whether a wireless client is associated."""
        ...

    def get_dhcp_leases(self) -> Any:
        """List the DHCP leases."""
        ...

    def reset_to_defaults(self, baseline_ssid: Optional[str] = None,
                          baseline_pass: Optional[str] = None,
                          wireless_interfaces: Any = None) -> Any:
        """Restore the router to a known baseline."""
        ...


class IdNet(Protocol):
    """The Box's ID net: ``Net.get(name, type=NetType.Id)``. Reads only.

    It holds two UIDs, one for the bench and one for the DUT; what they
    mean is in the project's repository. Change them with ``lager id set``.
    """

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    @property
    def source(self) -> str:
        """Where the UIDs are kept: ``virtual``, ``eeprom`` or ``usb``."""
        ...

    def read(self) -> Dict[str, Optional[str]]:
        """``{'bench': uid or None, 'dut': uid or None}``; raises when unreadable."""
        ...

    @property
    def bench_uid(self) -> Optional[str]:
        """The bench UID, or None when it is not set."""
        ...

    @property
    def dut_uid(self) -> Optional[str]:
        """The DUT UID, or None when it is not set."""
        ...


class HsmNet(Protocol):
    """A hardware security module: ``Net.get(name, type=NetType.Hsm)``."""

    @property
    def name(self) -> str:
        """The net's name."""
        ...

    def info(self) -> Dict[str, Any]:
        """Read firmware version, serial and algorithms (no login)."""
        ...

    def list_objects(self, type: Optional[str] = None, label: Optional[str] = None, *,
                     auth_key_id: int = 1, password: str) -> List[Dict[str, Any]]:
        """List stored objects."""
        ...

    def get_public_key(self, object_id: int, *, auth_key_id: int = 1, password: str) -> str:
        """Return a key's public half as PEM."""
        ...

    def sign(self, object_id: int, data: bytes, mechanism: str, *,
             auth_key_id: int = 1, password: str) -> bytes:
        """Sign ``data`` with a stored key."""
        ...

    def generate_key(self, object_id: int, algorithm: str, label: str = '',
                     domains: Sequence[int] = (1,), capabilities: Optional[Sequence[str]] = None, *,
                     auth_key_id: int = 1, password: str) -> Dict[str, Any]:
        """Generate a key on the device."""
        ...

    def delete_object(self, object_id: int, object_type: str = 'asymmetric-key', *,
                      auth_key_id: int = 1, password: str) -> None:
        """Delete one object."""
        ...
