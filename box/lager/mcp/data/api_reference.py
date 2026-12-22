# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Structured API reference for the lager.Net Python API, organised by NetType.

Exposed via the ``lager://reference/{net_type}`` MCP resource template
and consumed by ``plan_firmware_test`` to teach agents how to write
on-box test scripts.

The ``methods`` list for each NetType is *introspected* at module import
time from the canonical driver class (see ``_DRIVER_CLASSES`` below) and
overwrites the hand-written list in ``API_REFERENCE``. This keeps the
agent-facing reference in lock-step with the real driver implementations
so a driver rename can never silently mislead an agent.

The hand-written ``methods`` lists below are kept as a fallback for the
case where a driver class fails to import (e.g. development environments
without the C extensions installed) and as the source of truth for the
types with no driver class to read: ``Debug`` (procedural functions, no
Net subclass) and ``Analog``/``Logic`` (a bare ``Net`` proxying to the
instrument over RPC).

``gotchas`` and ``example_snippet`` cannot be introspected and are always
hand-curated.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

logger = logging.getLogger(__name__)

API_REFERENCE: dict[str, dict] = {
    "PowerSupply": {
        "net_type_enum": "NetType.PowerSupply",
        "get_pattern": 'psu = Net.get("supply1", type=NetType.PowerSupply)',
        "methods": [
            {"name": "set_voltage", "sig": "set_voltage(volts: float)", "desc": "Set the output voltage setpoint (V)"},
            {"name": "set_current", "sig": "set_current(amps: float)", "desc": "Set the current limit (A)"},
            {"name": "enable", "sig": "enable()", "desc": "Turn the output on"},
            {"name": "disable", "sig": "disable()", "desc": "Turn the output off"},
            {"name": "voltage", "sig": "voltage() -> float", "desc": "Read the measured output voltage (V). Takes no argument: use set_voltage() to set it"},
            {"name": "current", "sig": "current() -> float", "desc": "Read the measured output current (A). Takes no argument: use set_current() to set the limit"},
            {"name": "power", "sig": "power() -> float", "desc": "Read the measured output power (W)"},
            {"name": "voltage_setpoint", "sig": "voltage_setpoint() -> float", "desc": "Read the programmed voltage setpoint (V), not a measurement"},
            {"name": "current_setpoint", "sig": "current_setpoint() -> float", "desc": "Read the programmed current limit (A), not a measurement"},
            {"name": "state", "sig": "state() -> dict", "desc": "Read the output state (enabled, setpoints, measurements, protection)"},
            {"name": "set_ovp", "sig": "set_ovp(volts: float)", "desc": "Set the over-voltage protection limit (V)"},
            {"name": "set_ocp", "sig": "set_ocp(amps: float)", "desc": "Set the over-current protection limit (A)"},
            {"name": "get_ovp_limit", "sig": "get_ovp_limit() -> float", "desc": "Read the over-voltage protection limit (V)"},
            {"name": "get_ocp_limit", "sig": "get_ocp_limit() -> float", "desc": "Read the over-current protection limit (A)"},
            {"name": "is_ovp", "sig": "is_ovp() -> bool", "desc": "True when over-voltage protection has tripped"},
            {"name": "is_ocp", "sig": "is_ocp() -> bool", "desc": "True when over-current protection has tripped"},
            {"name": "clear_ovp", "sig": "clear_ovp()", "desc": "Clear an over-voltage protection trip"},
            {"name": "clear_ocp", "sig": "clear_ocp()", "desc": "Clear an over-current protection trip"},
        ],
        "gotchas": [
            "Always call set_voltage() BEFORE enable() — enabling with no voltage set may use the last-programmed value.",
            "Wrap tests in try/finally and call disable() in the finally block to avoid leaving supplies on.",
            "Readback values may differ slightly from setpoints due to instrument resolution.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'psu = Net.get("supply1", type=NetType.PowerSupply)\n'
            'try:\n'
            '    psu.set_voltage(3.3)\n'
            '    psu.set_current(1.0)\n'
            '    psu.enable()\n'
            '    import time; time.sleep(0.5)\n'
            '    v = psu.voltage()\n'
            '    print(f"Measured voltage: {v:.3f} V")\n'
            '    assert abs(v - 3.3) < 0.2, f"Voltage out of range: {v}"\n'
            'finally:\n'
            '    psu.disable()\n'
        ),
    },
    "GPIO": {
        "net_type_enum": "NetType.GPIO",
        "get_pattern": 'gpio = Net.get("gpio1", type=NetType.GPIO)',
        "methods": [
            {"name": "output", "sig": "output(level: int)", "desc": "Drive pin high (1) or low (0)"},
            {"name": "input", "sig": "input() -> int", "desc": "Read pin level (0 or 1)"},
            {"name": "wait_for_level", "sig": "wait_for_level(level: int, timeout: float) -> float", "desc": "Block until pin reaches level or timeout; returns elapsed seconds"},
        ],
        "gotchas": [
            "GPIO nets are LabJack/FT232H pins — they are box-side, not DUT-side. They drive signals INTO the DUT or read signals FROM the DUT.",
            "wait_for_level raises on timeout — wrap in try/except if you want to handle it gracefully.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'btn = Net.get("button1", type=NetType.GPIO)\n'
            'led = Net.get("led1", type=NetType.GPIO)\n'
            '\n'
            '# Simulate button press\n'
            'btn.output(1)\n'
            'import time; time.sleep(0.1)\n'
            '\n'
            '# Check DUT reacted\n'
            'assert led.input() == 1, "LED did not turn on after button press"\n'
            '\n'
            'btn.output(0)\n'
        ),
    },
    "ADC": {
        "net_type_enum": "NetType.ADC",
        "get_pattern": 'adc = Net.get("adc1", type=NetType.ADC)',
        "methods": [
            {"name": "input", "sig": "input() -> float", "desc": "Read voltage (V) from the ADC channel"},
        ],
        "gotchas": [
            "LabJack T7 ADC channels: 0-13 are single-ended (0-10 V default), 14+ are differential.",
            "For best accuracy, average several readings.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'adc = Net.get("vdd_sense", type=NetType.ADC)\n'
            'voltage = adc.input()\n'
            'print(f"VDD = {voltage:.3f} V")\n'
            'assert 3.1 < voltage < 3.5, f"VDD out of range: {voltage}"\n'
        ),
    },
    "DAC": {
        "net_type_enum": "NetType.DAC",
        "get_pattern": 'dac = Net.get("dac1", type=NetType.DAC)',
        "methods": [
            {"name": "output", "sig": "output(volts: float)", "desc": "Set output voltage (V)"},
        ],
        "gotchas": [
            "LabJack T7 DAC range: 0-5 V. Values outside this are clamped.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'dac = Net.get("test_signal", type=NetType.DAC)\n'
            'dac.output(2.5)  # Drive 2.5V into the DUT\n'
        ),
    },
    "UART": {
        "net_type_enum": "NetType.UART",
        "get_pattern": 'uart = Net.get("uart1", type=NetType.UART)',
        "methods": [
            {"name": "connect", "sig": "connect(baudrate=115200, timeout=1, **kwargs) -> serial.Serial", "desc": "Open a pyserial connection. Returns a standard serial.Serial object."},
            {"name": "get_path", "sig": "get_path() -> str", "desc": "Get the /dev/ttyUSBx device path"},
            {"name": "get_baudrate", "sig": "get_baudrate() -> int", "desc": "Get the default baudrate from net config"},
            {"name": "get_config", "sig": "get_config() -> dict", "desc": "Get full UART configuration"},
            {"name": "console.expect", "sig": "console.expect(pattern, timeout=10, since=None) -> ConsoleMatch", "desc": "Wait for a console line matching a regex (re.search). Raises ConsoleTimeout (a TimeoutError) on no match. Reads the box's shared capture, so other readers keep working."},
            {"name": "console.lines", "sig": "console.lines(since=None, timeout=0, max_lines=None) -> list[Line]", "desc": "Buffered console lines (seq, t, text) from a cursor, an age in seconds (-30), 'now', or None for everything held"},
            {"name": "console.send", "sig": "console.send(text) -> int", "desc": "Write one line (adds the net's line ending) under the console write lease"},
        ],
        "gotchas": [
            "connect() returns a standard pyserial Serial object — use ser.write(), ser.read(), ser.readline() etc.",
            "Always close the serial connection when done (use try/finally or with-statement pattern).",
            "For expect-style patterns use uart.console.expect(r'READY', timeout=20) instead of a read loop. The console is shared: `lager console` users and other scripts can read at the same time.",
            "connect() and get_path() pause the box's console capture of the net until the connection is closed or the script exits; use uart.console when you only read.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'uart = Net.get("uart1", type=NetType.UART)\n'
            'ser = uart.connect(baudrate=115200, timeout=2)\n'
            'try:\n'
            '    ser.reset_input_buffer()\n'
            '    ser.write(b"version\\r\\n")\n'
            '    import time; time.sleep(0.5)\n'
            '    response = ser.read(ser.in_waiting).decode("utf-8", errors="ignore")\n'
            '    print(f"DUT response: {response}")\n'
            '    assert "v1." in response, f"Unexpected version: {response}"\n'
            'finally:\n'
            '    ser.close()\n'
        ),
    },
    "SPI": {
        "net_type_enum": "NetType.SPI",
        "get_pattern": 'spi = Net.get("spi1", type=NetType.SPI)',
        "methods": [
            {"name": "config", "sig": "config(mode=0, bit_order='msb', frequency_hz=1000000, word_size=8, cs_active='low')", "desc": "Configure SPI bus parameters"},
            {"name": "read", "sig": "read(n_words=1, fill=0xFF) -> list[int]", "desc": "Clock out fill bytes and return received data"},
            {"name": "write", "sig": "write(data: list[int])", "desc": "Write data (discard read)"},
            {"name": "read_write", "sig": "read_write(data: list[int]) -> list[int]", "desc": "Full-duplex: write data, return simultaneous read"},
            {"name": "transfer", "sig": "transfer(n_words, data, fill=0xFF) -> list[int]", "desc": "Write data padded/truncated to n_words, return read"},
        ],
        "gotchas": [
            "Call config() before first transfer to set mode, frequency, etc.",
            "Data is list of ints (bytes). For hex display: [hex(b) for b in result].",
            "SPI is full-duplex — read_write() sends and receives simultaneously.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'spi = Net.get("spi1", type=NetType.SPI)\n'
            'spi.config(mode=0, frequency_hz=1_000_000)\n'
            '\n'
            '# Read JEDEC ID from a flash chip\n'
            'rx = spi.read_write([0x9F, 0x00, 0x00, 0x00])\n'
            'jedec_id = rx[1:]  # First byte is dummy\n'
            'print(f"JEDEC ID: {[hex(b) for b in jedec_id]}")\n'
        ),
    },
    "I2C": {
        "net_type_enum": "NetType.I2C",
        "get_pattern": 'i2c = Net.get("i2c1", type=NetType.I2C)',
        "methods": [
            {"name": "config", "sig": "config(frequency_hz=100000, pull_ups=True)", "desc": "Configure I2C bus"},
            {"name": "scan", "sig": "scan() -> list[int]", "desc": "Scan bus and return list of responding addresses"},
            {"name": "read", "sig": "read(address: int, num_bytes: int) -> list[int]", "desc": "Read bytes from device"},
            {"name": "write", "sig": "write(address: int, data: list[int])", "desc": "Write bytes to device"},
            {"name": "write_read", "sig": "write_read(address: int, data: list[int], num_bytes: int) -> list[int]", "desc": "Write then read in one transaction (register read pattern)"},
        ],
        "gotchas": [
            "Addresses are 7-bit (0x00-0x7F). Some datasheets show 8-bit addresses — shift right by 1.",
            "scan() is a quick way to verify device presence before reading/writing.",
            "write_read() is the standard register-read pattern: write register address, then read data.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'i2c = Net.get("i2c1", type=NetType.I2C)\n'
            '\n'
            '# Scan for devices\n'
            'devices = i2c.scan()\n'
            'print(f"Found devices at: {[hex(a) for a in devices]}")\n'
            '\n'
            '# Read WHO_AM_I register from accelerometer at 0x68\n'
            'who_am_i = i2c.write_read(0x68, [0x75], 1)\n'
            'print(f"WHO_AM_I = 0x{who_am_i[0]:02X}")\n'
        ),
    },
    "Debug": {
        "net_type_enum": "NetType.Debug",
        "get_pattern": 'dbg = Net.get("debug1", type=NetType.Debug)',
        "methods": [
            {"name": "connect", "sig": "connect(speed=None, transport=None, *, force=False, ignore_if_connected=False)", "desc": "Start the gdbserver for the probe. Pass ignore_if_connected=True to reuse an already-running server, or force=True to restart it."},
            {"name": "disconnect", "sig": "disconnect()", "desc": "Disconnect debug probe"},
            {"name": "session", "sig": "session(*, connect=True, ignore_if_connected=True, disconnect_on_exit=True) -> context_manager", "desc": "Scoped session: connects on entry (reusing a running server) and tears down on exit. Yields the net itself, so flash/rtt_defmt/reset all work inside the `with`. Preferred entry point — encodes the safe connect->flash->attach->reset ordering once."},
            {"name": "flash", "sig": "flash(firmware_path: str)", "desc": "Flash firmware binary (.hex/.elf/.bin) to DUT"},
            {"name": "reset", "sig": "reset(halt=False)", "desc": "Reset the DUT. halt=True stops at first instruction. Self-heals: retries with bounded backoff across the post-flash settling window (both J-Link and OpenOCD), so no manual retry wrapper is needed."},
            {"name": "erase", "sig": "erase()", "desc": "Mass-erase DUT flash memory (self-heals like reset)."},
            {"name": "read_memory", "sig": "read_memory(address: int, length: int) -> bytes", "desc": "Read raw memory from DUT (self-heals like reset)."},
            {"name": "rtt", "sig": "rtt(channel=0) -> context_manager", "desc": "Open a RAW RTT channel (context manager). Returns object with .write(), .read_some() and .read_until(pattern, timeout=10) -> re.Match (raises RttTimeout, a TimeoutError) — bytes are NOT defmt-decoded. Reconnect-aware: transparently re-attaches if a flash/reset bounces the server. Pauses a console capture of the channel while open."},
            {"name": "console", "sig": "console(channel=0) -> Console", "desc": "The box's shared console capture of RTT channel `channel` (named NET:rtt<channel>): .expect(pattern, timeout), .lines(since=), .send(text), like uart.console. Reads only while a GDB server runs. Text only; use rtt_defmt for defmt."},
            {"name": "rtt_defmt", "sig": "rtt_defmt(elf, channel=0) -> context_manager", "desc": "Open an RTT channel and decode defmt via defmt-print. Yields decoded log lines via read_line(timeout) / iteration. `elf` must match the flashed firmware. Reconnect-aware across flash/reset."},
            {"name": "status", "sig": "status() -> dict", "desc": "Get probe/target status"},
        ],
        "gotchas": [
            "Flash paths must be absolute or relative to the script's working directory on the box.",
            "Most embedded firmware (esp. Rust) logs via defmt, a compressed BINARY format. rtt().read_some() returns raw, still-encoded bytes — `.decode()` on defmt bytes yields garbage.",
            "For defmt firmware in a lager python script, use rtt_defmt(elf=...) — it pipes RTT through defmt-print (installed on the box) and gives you decoded text lines via read_line(timeout) or iteration. The elf must EXACTLY match the flashed firmware.",
            "Use plain rtt() only for human-readable (non-defmt) RTT, or when you want the raw byte stream. To wait for a line, use rtt.read_until(r'Booted', timeout=10) or dbg.console().expect(...) instead of a read_some loop.",
            "Alternative for interactive use: the CLI pipe from YOUR shell — `timeout 15 lager debug <NET> gdbserver --box <box-ip> --rtt 2>/dev/null | defmt-print -e build/app.elf` (RTT on stdout, status on stderr; the stream never ends so bound it with `timeout`). Read lager://guide/rtt-defmt for the full workflow.",
            "rtt_defmt streams until you stop reading — use a time budget / line count, or break out of the loop. Reset the DUT first (dbg.reset()) to catch boot logs.",
            "Prefer `with dbg.session() as s:` over manual connect()/disconnect() — it reuses a running server, guarantees teardown, and you call flash/rtt_defmt/reset on `s` inside the block.",
            "You do NOT need workarounds for flash/reset thrash: the in-process RTT reader is reconnect-aware (it re-attaches when flash/reset bounce the gdbserver instead of going silent), and reset/erase/read_memory self-heal with bounded retry. Keep one rtt_defmt loop open across a flash+reset; don't tear it down and re-open.",
            "A bare connect() raises JLinkAlreadyRunningError (or a RuntimeError on OpenOCD) if a gdbserver is already up for the probe. Use connect(ignore_if_connected=True) to reuse it, or connect(force=True) to restart it. ignore_if_connected=True is the safe default for a streaming/read script.",
            "If the firmware is already flashed, skip flash() — just connect(ignore_if_connected=True), reset(), then stream.",
            "DA1469x is the one special case: its flash() deliberately leaves the gdbserver DOWN (a software reset, not a server restart), and the self-heal will NOT auto-start it (auto-starting unhalted risks garbage QSPI-XIP reads). After flashing a DA1469x you MUST call connect() (or open a fresh session()) before reset()/read_memory(). RTT re-attach is still safe — it only resumes once you bring the server back up.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            'import time\n'
            '\n'
            'dbg = Net.get("debug1", type=NetType.Debug)\n'
            '\n'
            '# session() connects on entry (reusing a running server) and tears\n'
            '# down on exit. Work on `s` inside the block.\n'
            'lines = []\n'
            'with dbg.session() as s:\n'
            '    s.flash("build/app.elf")   # skip if already flashed; same elf as below\n'
            '\n'
            '    # Open the defmt reader ONCE and keep it across the reset — it is\n'
            '    # reconnect-aware, so the flash/reset server bounce will not kill it.\n'
            '    with s.rtt_defmt(elf="build/app.elf", channel=0) as logs:\n'
            '        s.reset()              # restart so we catch boot logs\n'
            '        deadline = time.time() + 10\n'
            '        while time.time() < deadline:\n'
            '            line = logs.read_line(timeout=1.0)\n'
            '            if line:\n'
            '                print(line)\n'
            '                lines.append(line)\n'
            '\n'
            'assert any("boot" in ln.lower() for ln in lines), "no boot log seen"\n'
            '\n'
            '# NOTE: DA1469x only — flash() leaves the server down on purpose, so\n'
            '# reconnect before reset/read_memory:\n'
            '#     with dbg.session() as s:\n'
            '#         s.flash("build/app.elf")\n'
            '#         s.connect(ignore_if_connected=True)  # required on DA1469x\n'
            '#         s.reset()\n'
            '\n'
            '# Plain-text (non-defmt) RTT instead? Use raw rtt():\n'
            '# with dbg.rtt(channel=0) as rtt:\n'
            '#     data = rtt.read_some(timeout=2)\n'
            '#     print(data.decode("utf-8", "replace"))\n'
        ),
    },
    "Battery": {
        "net_type_enum": "NetType.Battery",
        "get_pattern": 'batt = Net.get("battery1", type=NetType.Battery)',
        "methods": [
            {"name": "set_mode_battery", "sig": "set_mode_battery()", "desc": "Put the instrument in battery-simulator mode"},
            {"name": "soc", "sig": "soc(percent: float | None = None) -> float | None", "desc": "Set the state of charge (0-100 %); with no value, read it"},
            {"name": "voc", "sig": "voc(volts: float | None = None) -> float | None", "desc": "Set the open-circuit voltage (V); with no value, read it"},
            {"name": "capacity", "sig": "capacity(amp_hours: float | None = None) -> float | None", "desc": "Set the capacity (Ah); with no value, read it"},
            {"name": "current_limit", "sig": "current_limit(amps: float | None = None) -> float | None", "desc": "Set the current limit (A); with no value, read it"},
            {"name": "ovp", "sig": "ovp(volts: float | None = None) -> float | None", "desc": "Set the over-voltage protection limit (V); with no value, read it"},
            {"name": "ocp", "sig": "ocp(amps: float | None = None) -> float | None", "desc": "Set the over-current protection limit (A); with no value, read it"},
            {"name": "clear_ovp", "sig": "clear_ovp()", "desc": "Clear an over-voltage protection trip"},
            {"name": "clear_ocp", "sig": "clear_ocp()", "desc": "Clear an over-current protection trip"},
            {"name": "enable", "sig": "enable()", "desc": "Turn the simulator output on"},
            {"name": "disable", "sig": "disable()", "desc": "Turn the simulator output off"},
            {"name": "terminal_voltage", "sig": "terminal_voltage() -> float", "desc": "Read the measured terminal voltage (V)"},
            {"name": "current", "sig": "current() -> float", "desc": "Read the measured current (A). Takes no argument: use current_limit() to set the limit"},
            {"name": "esr", "sig": "esr(ohms: float | None = None) -> float | None", "desc": "Read the live series resistance (ohms); with a value, set the series-resistance offset"},
            {"name": "print_state", "sig": "print_state() -> dict", "desc": "Print and return the simulator state"},
        ],
        "gotchas": [
            "Call set_mode_battery() after configuring SOC/VOC to apply settings.",
            "Battery simulators (Keithley 2281S) have warm-up time after enable.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'batt = Net.get("battery1", type=NetType.Battery)\n'
            'try:\n'
            '    batt.soc(80)  # 80% charge\n'
            '    batt.set_mode_battery()\n'
            '    batt.enable()\n'
            '    import time; time.sleep(1)\n'
            '    v = batt.terminal_voltage()\n'
            '    i = batt.current()\n'
            '    print(f"Battery: {v:.2f}V, {i*1000:.1f}mA")\n'
            'finally:\n'
            '    batt.disable()\n'
        ),
    },
    "ELoad": {
        "net_type_enum": "NetType.ELoad",
        "get_pattern": 'eload = Net.get("eload1", type=NetType.ELoad)',
        "methods": [
            {"name": "current", "sig": "current(amps: float)", "desc": "Set constant-current load value"},
            {"name": "voltage", "sig": "voltage(volts: float)", "desc": "Set constant-voltage load value"},
            {"name": "resistance", "sig": "resistance(ohms: float)", "desc": "Set constant-resistance load value"},
            {"name": "power", "sig": "power(watts: float)", "desc": "Set constant-power load value"},
            {"name": "enable", "sig": "enable()", "desc": "Enable the electronic load"},
            {"name": "disable", "sig": "disable()", "desc": "Disable the electronic load"},
            {"name": "measured_voltage", "sig": "measured_voltage() -> float", "desc": "Read measured voltage"},
            {"name": "measured_current", "sig": "measured_current() -> float", "desc": "Read measured current"},
        ],
        "gotchas": [
            "Set the load mode (current/voltage/resistance/power) before enabling.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'eload = Net.get("eload1", type=NetType.ELoad)\n'
            'try:\n'
            '    eload.current(0.5)  # 500mA constant current\n'
            '    eload.enable()\n'
            '    import time; time.sleep(1)\n'
            '    v = eload.measured_voltage()\n'
            '    print(f"Voltage under load: {v:.3f}V")\n'
            'finally:\n'
            '    eload.disable()\n'
        ),
    },
    "Solar": {
        "net_type_enum": "NetType.Solar",
        "get_pattern": 'pv = Net.get("solar1", type=NetType.Solar)',
        "methods": [
            {"name": "enable", "sig": "enable()",
             "desc": "Connect and start photovoltaic simulation mode"},
            {"name": "disable", "sig": "disable()",
             "desc": "Stop the simulation and disconnect"},
            {"name": "irradiance", "sig": "irradiance(value=None) -> float | None",
             "desc": "Set the irradiance (0-1500 W/m^2) when given; return the irradiance"},
            {"name": "resistance", "sig": "resistance(value=None) -> float | None",
             "desc": "Set the dynamic panel resistance (ohm) when given; return it"},
            {"name": "mpp_current", "sig": "mpp_current() -> float | None",
             "desc": "Current at the maximum power point (A)"},
            {"name": "mpp_voltage", "sig": "mpp_voltage() -> float | None",
             "desc": "Voltage at the maximum power point (V)"},
            {"name": "temperature", "sig": "temperature() -> float | None",
             "desc": "Simulated cell temperature (C)"},
            {"name": "voc", "sig": "voc() -> float | None",
             "desc": "Open-circuit voltage (V)"},
        ],
        "gotchas": [
            "A solar net drives an EA PSB supply in PV simulation mode; it has no set_voltage().",
            "Reads return None when the instrument gives no number.",
            "Call disable() in a finally block so the simulation does not keep running.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'pv = Net.get("solar1", type=NetType.Solar)\n'
            'try:\n'
            '    pv.enable()\n'
            '    pv.irradiance(800)\n'
            '    print("Voc:", pv.voc(), "V")\n'
            'finally:\n'
            '    pv.disable()\n'
        ),
    },
    "Thermocouple": {
        "net_type_enum": "NetType.Thermocouple",
        "get_pattern": 'tc = Net.get("temp1", type=NetType.Thermocouple)',
        "methods": [
            {"name": "read", "sig": "read() -> float", "desc": "Read temperature in degrees Celsius"},
        ],
        "gotchas": [
            "Phidget thermocouples need a few seconds after first read to stabilize.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'tc = Net.get("temp1", type=NetType.Thermocouple)\n'
            'temp = tc.read()\n'
            'print(f"Temperature: {temp:.1f}°C")\n'
            'assert 15 < temp < 45, f"Temperature out of range: {temp}"\n'
        ),
    },
    "DMM": {
        "net_type_enum": "NetType.DMM",
        "get_pattern": 'dmm = Net.get("dmm1", type=NetType.DMM)',
        "methods": [
            {"name": "measure",
             "sig": "measure(function, range=None, nplc=None, sensor=None) -> float | None",
             "desc": "Configure and take one reading. function is one of dcv, acv, dci, aci, "
                     "res, fres, cont, diode, freq, period, cap, temp. Returns None on "
                     "overload or an open input"},
            {"name": "errors", "sig": "errors() -> list[str]",
             "desc": "Drain the meter's SCPI error queue"},
            {"name": "identify", "sig": "identify() -> str", "desc": "Return the *IDN? reply"},
        ],
        "gotchas": [
            "range is the full-scale value in base units (20 for the 20 V range, 2e-6 for "
            "2 uF); an unsupported range or NPLC raises instead of being rounded.",
            "nplc applies to dcv, dci, res and fres only.",
            "Temperature is returned in degrees Celsius.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'dmm = Net.get("dmm1", type=NetType.DMM)\n'
            'v = dmm.measure("dcv", range=20, nplc=10)\n'
            'assert v is not None and 3.2 < v < 3.4, f"3V3 rail out of range: {v}"\n'
        ),
    },
    "BleSniffer": {
        "net_type_enum": "NetType.BleSniffer",
        "get_pattern": 'sniffer = Net.get("sniffer1", type=NetType.BleSniffer)',
        "methods": [
            {"name": "capture",
             "sig": "capture(duration=10.0, follow=None, address_type=None, "
                    "follow_by_name=None, only_advertising=False, coded=False, "
                    "rssi_cut_off=None, out=None) -> dict",
             "desc": "Capture Bluetooth LE radio traffic for duration seconds (1-86400) to a "
                     "pcap file. Returns file (a path on the box), bytes, packets, duration "
                     "(measured), port, firmware, followed (address a follow request was sent "
                     "for, or None), follow_seen (whether anything from it was captured; None "
                     "without a follow) and stopped. out defaults to a new file in "
                     "lager.output_dir()"},
            {"name": "scan", "sig": "scan(duration=5.0, address=None, channels=None) -> dict",
             "desc": "List the devices heard advertising in duration seconds (1-86400); no "
                     "file is written. Returns devices (one dict per device, strongest mean "
                     "RSSI first: address, address_type, name, packets, rssi_mean, pdu_types, "
                     "connectable, scannable, flags, tx_power, appearance, services, "
                     "service_data, manufacturer_data, and the payloads in hex as data and "
                     "scan_response), packets, duration (measured), port, firmware and "
                     "stopped. address (AA:BB:CC:DD:EE:FF) limits devices to that one; "
                     "channels (one to three of 37, 38, 39, e.g. [38]) limits the "
                     "advertising channels listened on"},
            {"name": "rssi",
             "sig": "rssi(duration=10.0, address=None, channels=None) -> dict",
             "desc": "Measure the RSSI of each advertising device for duration seconds "
                     "(1-86400); no file is written. Returns the same keys as scan(), but "
                     "each device has address, address_type, name, packets, rssi_min, "
                     "rssi_mean, rssi_max in dBm, and channels with the same statistics per "
                     "channel"},
            {"name": "status", "sig": "status() -> dict",
             "desc": "Report serial, port, present and busy without opening the sniffer"},
        ],
        "gotchas": [
            "The sniffer runs Nordic's nRF Sniffer for Bluetooth LE firmware (USB 1915:522a).",
            ("capture(), scan() and rssi() block for their whole duration; a second one on "
             "the same sniffer raises BleSnifferBusyError (from lager.protocols.ble_sniffer)."),
            ("scan() and rssi() count legacy advertising and scan responses that passed "
             "their CRC. They do not count extended or Coded-PHY advertising, or connection "
             "packets; an address that was not heard gives an empty devices list."),
            ("scan() is passive: it sends no scan request, so name and scan_response can be "
             "None for a device that puts its name in the scan response. Use scan() to find "
             "a device's address for capture(follow=...)."),
            ("An attached lager python run ends at 300 s including start-up: keep attached "
             "captures under about 280 s and run longer ones with --detach."),
            ("Without follow or follow_by_name the sniffer records advertising and connection "
             "requests only, never connection traffic; follow the device before it connects."),
            ("follow takes AA:BB:CC:DD:EE:FF. Leave address_type None to take it from the "
             "device's advertising; a wrong type follows nothing. Check follow_seen."),
            ("follow_by_name matches the exact name in legacy advertising or scan responses "
             "only, and cannot be combined with coded."),
            ("only_advertising needs follow or follow_by_name. rssi_cut_off drops advertising "
             "packets only."),
            "The pcap link type is NORDIC_BLE (272); Wireshark and tshark decode it.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'sniffer = Net.get("sniffer1", type=NetType.BleSniffer)\n'
            'result = sniffer.capture(duration=10)\n'
            'assert result["packets"] > 0, "No Bluetooth LE packets captured"\n'
            '\n'
            '# Follow the DUT while it connects\n'
            'dut = sniffer.capture(duration=30, follow="C0:FF:EE:00:12:34")\n'
            'assert dut["follow_seen"], "Nothing from the DUT was captured"\n'
        ),
    },
    "WattMeter": {
        "net_type_enum": "NetType.WattMeter",
        "get_pattern": 'watt = Net.get("watt1", type=NetType.WattMeter)',
        "methods": [
            {"name": "read", "sig": "read() -> float", "desc": "Read power in watts"},
            {"name": "read_all", "sig": "read_all() -> dict", "desc": "Read voltage, current, and power"},
        ],
        "gotchas": [
            "Yocto-Watt is an inline power meter — it must be wired in series with the DUT power path.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'watt = Net.get("watt1", type=NetType.WattMeter)\n'
            'readings = watt.read_all()\n'
            'print(f"Power: {readings}")\n'
        ),
    },
    "Usb": {
        "net_type_enum": "NetType.Usb",
        "get_pattern": 'usb = Net.get("usb1", type=NetType.Usb)',
        "methods": [
            {"name": "enable", "sig": "enable()", "desc": "Enable USB port (power on)"},
            {"name": "disable", "sig": "disable()", "desc": "Disable USB port (power off)"},
        ],
        "gotchas": [
            "USB power cycling is useful for resetting DUTs that charge or boot via USB.",
            "Allow 1-2 seconds after enable for USB enumeration.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            'import time\n'
            '\n'
            'usb = Net.get("usb1", type=NetType.Usb)\n'
            'usb.disable()\n'
            'time.sleep(1)\n'
            'usb.enable()\n'
            'time.sleep(2)  # Wait for enumeration\n'
        ),
    },
    "EnergyAnalyzer": {
        "net_type_enum": "NetType.EnergyAnalyzer",
        "get_pattern": 'energy = Net.get("energy1", type=NetType.EnergyAnalyzer)',
        "methods": [
            {"name": "read_energy", "sig": "read_energy(duration: float) -> dict", "desc": "Integrate energy over duration (seconds). Returns joules, watt-hours, coulombs."},
            {"name": "read_stats", "sig": "read_stats(duration: float) -> dict", "desc": "Compute current/voltage/power statistics over duration."},
        ],
        "gotchas": [
            "Duration is how long to sample — longer durations give more accurate averages.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'energy = Net.get("energy1", type=NetType.EnergyAnalyzer)\n'
            'stats = energy.read_stats(5.0)  # Sample for 5 seconds\n'
            'print(f"Average power: {stats}")\n'
        ),
    },
    "Router": {
        "net_type_enum": "NetType.Router",
        "get_pattern": 'router = Net.get("router1", type=NetType.Router)',
        "methods": [
            {"name": "connect", "sig": "connect() -> dict", "desc": "Verify connectivity by fetching system identity"},
            {"name": "block_internet", "sig": "block_internet()", "desc": "Block all internet access by dropping forwarded traffic"},
            {"name": "block_dns", "sig": "block_dns()", "desc": "Block DNS resolution by dropping port 53 traffic"},
            {"name": "remove_firewall_rules", "sig": "remove_firewall_rules()", "desc": "Remove all test-tagged firewall filter rules"},
        ],
        "gotchas": [
            "This is the bench's network fault-injection tool. It degrades the network the DUT is on -- it does not touch the DUT.",
            "block_internet, block_dns, block_port and add_bandwidth_limit all add TEST-TAGGED rules. Always undo them in a finally block with remove_firewall_rules() / remove_bandwidth_limits(), or the next test runs on a broken network.",
            "reset_to_defaults() restores a known baseline and is the safest teardown when a test changed SSIDs or security profiles.",
            "reboot() returns as soon as the router accepts the command. Follow it with wait_for_ready(), which polls until the REST API answers again.",
            "A router net may be saved with role 'router' or the legacy 'mikrotik'. Both resolve to this driver.",
            "Blocking the internet does NOT disconnect the DUT from wifi -- that is the point. Use disable_interface() when you want the AP to vanish instead.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'router = Net.get("router1", type=NetType.Router)\n'
            'dut = Net.get("debug1", type=NetType.Debug)\n'
            'try:\n'
            '    # Firmware should survive losing the internet without losing the AP.\n'
            '    router.block_internet()\n'
            '    import time; time.sleep(30)\n'
            '    assert router.is_client_connected(), "DUT dropped off the AP"\n'
            'finally:\n'
            '    router.remove_firewall_rules()\n'
        ),
    },
    "Id": {
        "net_type_enum": "NetType.Id",
        "get_pattern": 'ident = Net.get("id", type=NetType.Id)',
        "methods": [
            {"name": "read", "sig": "read() -> dict", "desc": "{'bench': uid or None, 'dut': uid or None}"},
            {"name": "bench_uid", "sig": "bench_uid -> str | None", "desc": "The bench UID (property)"},
            {"name": "dut_uid", "sig": "dut_uid -> str | None", "desc": "The DUT UID (property)"},
            {"name": "source", "sig": "source -> str", "desc": "Where the UIDs are kept: virtual, eeprom or usb (property)"},
        ],
        "gotchas": [
            "Read only. The UIDs are changed with `lager id set`, which needs the bench policy's flash permission on the ID net.",
            "A UID says which bench or DUT this is; what it means is in the project's lager.yaml registry, not on the Box.",
            "read() raises when the store cannot be read (a blank or corrupted EEPROM, a missing USB stick); it never returns a guess.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'ident = Net.get("id", type=NetType.Id)\n'
            'uids = ident.read()\n'
            'print(f"bench {uids[\'bench\']}, DUT {uids[\'dut\']}")\n'
        ),
    },
    "Hsm": {
        "net_type_enum": "NetType.Hsm",
        "get_pattern": 'hsm = Net.get("hsm1", type=NetType.Hsm)',
        "methods": [
            {"name": "info", "sig": "info() -> dict", "desc": "Firmware, serial, log usage and algorithms (no login)"},
            {"name": "echo", "sig": "echo(data: bytes) -> bytes", "desc": "Send data and return what the device sends back (no login)"},
            {"name": "list_objects", "sig": "list_objects(type=None, label=None, *, auth_key_id=1, password) -> list[dict]", "desc": "List stored objects"},
            {"name": "generate_key", "sig": "generate_key(object_id, algorithm, label='', domains=(1,), capabilities=None, *, auth_key_id=1, password) -> dict", "desc": "Generate an asymmetric key; returns id and public_key_pem"},
            {"name": "get_public_key", "sig": "get_public_key(object_id, *, auth_key_id=1, password) -> str", "desc": "Public key as PEM"},
            {"name": "sign", "sig": "sign(object_id, data: bytes, mechanism, *, auth_key_id=1, password) -> bytes", "desc": "Sign data, e.g. mechanism 'ecdsa-sha256'"},
            {"name": "delete_object", "sig": "delete_object(object_id, object_type='asymmetric-key', *, auth_key_id=1, password)", "desc": "Delete one object"},
            {"name": "reset", "sig": "reset(*, auth_key_id=1, password)", "desc": "Erase every object and restore the factory login"},
        ],
        "gotchas": [
            "Every method except info() and echo() logs in, and needs the auth key password. Ask the user for it; never guess it and never write it into a script or a log.",
            "reset() and delete_object() cannot be undone. Do not call them unless the user asked for that operation.",
            "Each call opens and closes the device, so a script can use the HSM while nothing else holds it. For many operations in a row, use `with hsm.session(password=...) as s:` to log in once.",
        ],
        "example_snippet": (
            'import os\n'
            'from lager import Net, NetType\n'
            '\n'
            'hsm = Net.get("hsm1", type=NetType.Hsm)\n'
            'print(hsm.info())\n'
            'pw = os.environ["LAGER_HSM_PASSWORD"]\n'
            'key = hsm.generate_key(0, "ec-p256", label="test", password=pw)\n'
            'try:\n'
            '    sig = hsm.sign(key["id"], b"hello", "ecdsa-sha256", password=pw)\n'
            '    assert sig\n'
            'finally:\n'
            '    hsm.delete_object(key["id"], password=pw)\n'
        ),
    },
    "Arm": {
        "net_type_enum": "NetType.Arm",
        "get_pattern": 'arm = Net.get("arm1", type=NetType.Arm)',
        "methods": [
            {"name": "position", "sig": "position() -> tuple", "desc": "Return the current (x, y, z) in mm"},
            {"name": "move_to", "sig": "move_to(x: float, y: float, z: float, *, timeout: float = 15.0)", "desc": "Absolute move, blocking until the arm arrives"},
            {"name": "go_home", "sig": "go_home()", "desc": "Move to the home position (X0 Y300 Z0)"},
        ],
        "gotchas": [
            "All coordinates are MILLIMETRES, and the arm enforces its own workspace bounds -- an out-of-range target is refused, not clamped.",
            "Moves BLOCK on the box until the arm arrives, so a move is not a place to poll from. The box-side default timeout is 15s.",
            "disable_motor() releases the steppers: the arm becomes back-driveable and will sag under its own weight. Do not leave it disabled over a workpiece.",
            "Never call save_position() or read_and_save_position() in a test. Both send M889, which overwrites the arm's stored joint calibration; every later move is computed from it, and only the manual Rotrics recalibration procedure restores it.",
            "set_acceleration() reads the values back and raises SettingNotAppliedError if the arm reports different ones. Omit retract_acceleration to keep the arm's current value. get_acceleration() returns (print, travel, retract).",
            "The arm is physical. Clear its workspace before a test runs unattended -- there is no collision detection.",
            "dealy_ms / dealy_s are the original misspelled names, kept for compatibility. Prefer delay_ms / delay_s.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'arm = Net.get("arm1", type=NetType.Arm)\n'
            'try:\n'
            '    arm.enable_motor()\n'
            '    arm.go_home()\n'
            '    arm.move_to(50.0, 250.0, -20.0)   # press the DUT button\n'
            '    x, y, z = arm.position()\n'
            '    print(f"arm at ({x:.1f}, {y:.1f}, {z:.1f}) mm")\n'
            'finally:\n'
            '    arm.go_home()\n'
        ),
    },
    "Webcam": {
        "net_type_enum": "NetType.Webcam",
        "get_pattern": 'cam = Net.get("cam1", type=NetType.Webcam)',
        "methods": [
            {"name": "start", "sig": "start(box_ip: str) -> dict", "desc": "Start the MJPEG stream and return its URL"},
            {"name": "stop", "sig": "stop() -> bool", "desc": "Stop the stream; False if none was running"},
            {"name": "is_active", "sig": "is_active() -> bool", "desc": "Whether a stream is currently running"},
            {"name": "snapshot", "sig": "snapshot(raw: bool = False, *, region=None, center=None, zoom=None, max_size=None, grid=False, fresh=False, full_res=False) -> bytes", "desc": "One JPEG from the running stream; raw=True skips the viewer's zoom, rotation and flips. region=(x1, y1, x2, y2), or center=(x, y) with zoom, keeps that part of the picture and leaves the stream's view alone; full_res=True takes it in the camera's largest mode; grid=True draws labeled coordinates; fresh=True waits for a frame taken after the call"},
            {"name": "record", "sig": "record(duration: float = 5.0, path: str | None = None, *, fps=None, max_size=None) -> str", "desc": "Record up to 60 s of what the stream shows to an MPEG-4 .mp4; defaults to the run's output folder; returns when the recording is over"},
            {"name": "view", "sig": "view() -> dict", "desc": "The stream's zoom, center (x, y), region on screen and orientation, as fractions of the picture"},
            {"name": "set_view", "sig": "set_view(**changes) -> dict", "desc": "Change zoom, x, y, dx, dy, zoom_by, region, rotate, flip_h, flip_v or reset in one step, for every viewer; returns the view and the fields it clamped"},
            {"name": "frame", "sig": "frame(raw: bool = True) -> numpy.ndarray", "desc": "The newest frame decoded as a BGR array, for OpenCV"},
            {"name": "controls", "sig": "controls() -> dict", "desc": "The camera's image controls, each with its value and range"},
            {"name": "set_control", "sig": "set_control(name: str, value) -> bool", "desc": "Set one control and keep it for this net; numbers are clamped to the camera's range"},
            {"name": "lock_controls", "sig": "lock_controls(**overrides) -> dict", "desc": "Turn every auto mode off, keep the rest, save it all; returns ok and a wanted/actual readback"},
        ],
        "gotchas": [
            "start() is idempotent -- calling it while a stream is up reports the existing one rather than starting a second.",
            "The stream URL points at the box as the CLIENT reached it, so a URL captured on one network may not resolve from another.",
            "snapshot() and frame() read from the running stream and raise RuntimeError when it is stopped: call start() first.",
            "The stream's zoom scales a part of the frame up and adds no detail: 4x on a 640x480 stream is 160x120 camera pixels. To read small things, use snapshot(region=..., full_res=True), which also leaves the stream as viewers see it.",
            "Positions are fractions of the picture: (0, 0) is the top left, (1, 1) the bottom right. snapshot(grid=True) draws them on the picture.",
            "full_res=True stops the stream for 2 to 4 seconds while the camera takes one frame in its largest mode.",
            "Starting a stream changes no camera control. Only values set through set_control() or lock_controls() are put back at each start.",
            "A long manual exposure can hold the frame rate below the mode's without any error; read the stream's /api/fps to see the real rate.",
            "Always stop() in teardown: the stream holds the camera open and the next test cannot start one.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'cam = Net.get("cam1", type=NetType.Webcam)\n'
            'try:\n'
            '    info = cam.start("192.168.1.42")\n'
            '    print(f"watch the DUT at {info}")\n'
            '    import time; time.sleep(10)\n'
            'finally:\n'
            '    cam.stop()\n'
        ),
    },
    "Audio": {
        "net_type_enum": "NetType.Audio",
        "get_pattern": 'mic = Net.get("brio-mic", type=NetType.Audio)',
        "methods": [
            {"name": "level", "sig": "level(duration: float = 1.0, band: tuple | None = None) -> dict", "desc": "Listen and return rms_dbfs, peak_dbfs and dominant_hz; with band=(lo_hz, hi_hz) also band_dbfs"},
            {"name": "noise_floor", "sig": "noise_floor(duration: float = 1.0, band: tuple | None = None) -> float", "desc": "The detection level in dBFS with the device idle, to use as a baseline"},
            {"name": "is_sound_present", "sig": "is_sound_present(duration=1.0, band=None, threshold_dbfs=None, baseline_dbfs=None, margin_db=None) -> bool", "desc": "Whether the level over a capture beats the threshold"},
            {"name": "detect", "sig": "detect(duration=1.0, band=None, threshold_dbfs=None, baseline_dbfs=None, margin_db=None) -> dict", "desc": "Like is_sound_present but returns present, level_dbfs, threshold_dbfs and dominant_hz"},
            {"name": "wait_for_sound", "sig": "wait_for_sound(timeout=5.0, band=None, threshold_dbfs=None, baseline_dbfs=None, margin_db=None) -> float | None", "desc": "Seconds until the level first beats the threshold, or None on timeout"},
            {"name": "wait_for_silence", "sig": "wait_for_silence(timeout=5.0, band=None, threshold_dbfs=None, baseline_dbfs=None, margin_db=None) -> float | None", "desc": "Seconds until the level first drops to the threshold or below, or None on timeout"},
            {"name": "record", "sig": "record(duration: float = 3.0, path: str | None = None) -> str", "desc": "Record up to 30 s to a mono 48 kHz WAV; defaults to the run's output folder"},
        ],
        "gotchas": [
            "There is no default threshold: give threshold_dbfs, or baseline_dbfs from noise_floor() taken with the device idle plus margin_db (default 10).",
            "Levels are dBFS against 16-bit full scale; a full-scale sine reads about -3 dBFS RMS. The idle level depends on the room and the sound card's mic gain, so measure noise_floor() on the bench.",
            "A vibration motor shows in a narrow band long before it moves the overall level: pass band=(lo_hz, hi_hz) and use the same band for noise_floor() and the check.",
            "A capture holds the sound card; a second call at the same time fails with a 'busy' error rather than waiting.",
            "level, detect and the wait_* calls accept 0.1 to 60 s; record() accepts 0.1 to 30 s.",
            "Mic gain differs between a Mac box and a Linux box: measure thresholds on the box that runs the test.",
        ],
        "example_snippet": (
            'import time\n'
            'from lager import Net, NetType\n'
            '\n'
            'mic = Net.get("brio-mic", type=NetType.Audio)\n'
            'band = (150, 300)  # the motor\'s hum, in Hz\n'
            '\n'
            'floor = mic.noise_floor(duration=1.0, band=band)  # motor off\n'
            'motor.on()\n'
            'time.sleep(0.5)\n'
            'result = mic.detect(duration=1.0, band=band, baseline_dbfs=floor, margin_db=10)\n'
            'assert result["present"], f"motor not audible: {result}"\n'
        ),
    },
    "Wifi": {
        "net_type_enum": "NetType.Wifi",
        "get_pattern": 'wifi = Net.get("wifi1", type=NetType.Wifi)',
        "methods": [
            {"name": "enable", "sig": "enable()", "desc": "Restore the DUT's internet access via the router's parental controls"},
            {"name": "disable", "sig": "disable()", "desc": "Cut the DUT's internet access, leaving it associated to the AP"},
        ],
        "gotchas": [
            "This net type drives an ASUS router's parental-control API to allow or deny ONE DUT by MAC address. It is not the box's own wifi interface and it is not a MikroTik router net.",
            "disable() leaves the DUT associated to the access point -- it loses routing, not the link. That is the distinction being tested.",
            "The MAC, hostname and router credentials come from the saved net's location record, so the net can only gate the device it was configured for.",
            "Always re-enable in a finally block, or the DUT stays cut off for every later test.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'wifi = Net.get("wifi1", type=NetType.Wifi)\n'
            'try:\n'
            '    wifi.disable()          # DUT stays on the AP, loses the internet\n'
            '    import time; time.sleep(60)\n'
            '    # assert the firmware retried rather than rebooting\n'
            'finally:\n'
            '    wifi.enable()\n'
        ),
    },
    "Analog": {
        "net_type_enum": "NetType.Analog",
        "get_pattern": 'scope = Net.get("scope1", type=NetType.Analog)',
        "methods": [
            {"name": "start_capture", "sig": "start_capture()", "desc": "Start continuous acquisition"},
            {"name": "stop_capture", "sig": "stop_capture()", "desc": "Stop acquisition"},
            {"name": "start_single_capture", "sig": "start_single_capture()", "desc": "Arm for one acquisition, then stop"},
            {"name": "force_trigger", "sig": "force_trigger()", "desc": "Trigger now instead of waiting for the condition"},
            {"name": "measurement.voltage_peak_to_peak", "sig": "measurement.voltage_peak_to_peak() -> float", "desc": "Vpp on this net's channel"},
            {"name": "measurement.voltage_max", "sig": "measurement.voltage_max() -> float", "desc": "Highest sample, in volts"},
            {"name": "measurement.voltage_min", "sig": "measurement.voltage_min() -> float", "desc": "Lowest sample, in volts"},
            {"name": "measurement.voltage_rms", "sig": "measurement.voltage_rms() -> float", "desc": "RMS voltage"},
            {"name": "measurement.voltage_average", "sig": "measurement.voltage_average() -> float", "desc": "Mean voltage"},
            {"name": "measurement.frequency", "sig": "measurement.frequency() -> float", "desc": "Frequency in Hz; needs a full cycle on screen"},
            {"name": "measurement.period", "sig": "measurement.period() -> float", "desc": "Period in seconds; needs a full cycle on screen"},
            {"name": "measurement.all", "sig": "measurement.all() -> dict", "desc": "Every measurement on this net's analog channel, keyed 'vpp', 'vmax', 'frequency', ...; a Rigol reads them from its own measurement set, a PicoScope computes them from one capture"},
            {"name": "trace_settings.set_volts_per_div", "sig": "trace_settings.set_volts_per_div(volts: float)", "desc": "Vertical scale for this net's channel"},
            {"name": "trace_settings.set_time_per_div", "sig": "trace_settings.set_time_per_div(seconds: float)", "desc": "Timebase, shared by every channel"},
            {"name": "trigger_settings.set_mode_auto", "sig": "trigger_settings.set_mode_auto()", "desc": "Free-run, triggering on its own if the condition never fires"},
            {"name": "trigger_settings.set_mode_normal", "sig": "trigger_settings.set_mode_normal()", "desc": "Capture only on a real trigger"},
            {"name": "trigger_settings.set_mode_single", "sig": "trigger_settings.set_mode_single()", "desc": "One capture, then stop"},
            {"name": "trigger_settings.get_status", "sig": "trigger_settings.get_status() -> str", "desc": "Trigger state, e.g. 'WAIT' or 'READY'"},
            {"name": "trigger_settings.edge.set_level", "sig": "trigger_settings.edge.set_level(volts: float)", "desc": "Edge trigger level, in probe-tip volts"},
            {"name": "trigger_settings.edge.set_slope_rising", "sig": "trigger_settings.edge.set_slope_rising()", "desc": "Trigger on the rising edge"},
            {"name": "trigger_settings.edge.set_slope_falling", "sig": "trigger_settings.edge.set_slope_falling()", "desc": "Trigger on the falling edge"},
            {"name": "capture", "sig": "capture(timeout=None) -> CaptureFrame", "desc": "One triggered capture, samples included; on a Rigol this is the scope's exact record"},
            {"name": "stream_frames", "sig": "stream_frames(count: int = 1) -> Iterator[CaptureFrame]", "desc": "Yield decoded captures as they arrive; a Rigol needs a live view paired with `lager nets set-capture`"},
        ],
        "gotchas": [
            "A scope net is ONE CHANNEL. Four channels means four nets, and enabling one does not enable the others. `measurement` and `trace_settings` act on this net's channel; the timebase and the trigger are shared by the whole instrument.",
            "Methods reach the instrument through an RPC proxy rather than a local driver class, so this list is hand-maintained -- consult `lager scope --help` on the box for the authoritative surface.",
            "On a PicoScope each named measurement takes its own capture, so asking for vpp and then frequency measures two different captures and the numbers need not agree. Use measurement.all() when an assertion depends on more than one of them.",
            "Rigol and PicoScope share this surface but not all of it. A PicoScope has no on-screen display, so `cursor.*` and `autoscale()` raise UnsupportedScopeFeature naming the gap rather than returning a misleading zero. A Rigol streams only once a live view is paired with `lager nets set-capture`, and `stream_frames()` raises UnsupportedScopeFeature until then. Catch UnsupportedScopeFeature if a script has to run on either.",
            "PicoScope measurements are computed by the daemon from the captured block, not read off the instrument, so a quantity that needs a full cycle (period, frequency, duty cycle) raises rather than returning zero when the capture does not hold one.",
            "Reachable from the box HTTP API on port 9000, but not yet from the Rust crate: the scope handle there is still a stub.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'scope = Net.get("scope1", type=NetType.Analog)\n'
            'scope.trace_settings.set_volts_per_div(1.0)\n'
            'scope.trace_settings.set_time_per_div(0.001)\n'
            'scope.trigger_settings.set_mode_auto()\n'
            'scope.start_capture()\n'
            'try:\n'
            '    vpp = scope.measurement.voltage_peak_to_peak()\n'
            '    print(f"peak-to-peak: {vpp:.3f} V")\n'
            '    assert vpp > 3.0, f"signal too small: {vpp}"\n'
            'finally:\n'
            '    scope.stop_capture()\n'
        ),
    },
    "Logic": {
        "net_type_enum": "NetType.Logic",
        "get_pattern": 'logic = Net.get("logic1", type=NetType.Logic)',
        "methods": [
            {"name": "enable", "sig": "enable()", "desc": "Enable this logic-analyzer channel"},
            {"name": "disable", "sig": "disable()", "desc": "Disable this logic-analyzer channel"},
            {"name": "set_signal_threshold", "sig": "set_signal_threshold(voltage: float)", "desc": "Set the logic threshold voltage for the pod"},
            {"name": "start_single_capture", "sig": "start_single_capture()", "desc": "Arm a single-shot capture"},
        ],
        "gotchas": [
            "A logic net is ONE DIGITAL CHANNEL on a mixed-signal scope, and shares the physical instrument with every scope net on the same address.",
            "set_signal_threshold applies to the whole digital pod, not to one channel -- setting it for one net moves it for its neighbours.",
            "Methods reach the instrument through an RPC proxy rather than a local driver class, so this list is hand-maintained.",
            "Not reachable from the Rust crate: the box has no HTTP endpoint for logic capture yet.",
        ],
        "example_snippet": (
            'from lager import Net, NetType\n'
            '\n'
            'logic = Net.get("logic1", type=NetType.Logic)\n'
            'logic.set_signal_threshold(1.65)   # 3V3 logic\n'
            'logic.enable()\n'
            'logic.start_single_capture()\n'
        ),
    },
}


# ---------------------------------------------------------------------------
# Driver introspection — overwrites hand-written `methods` at import time
# ---------------------------------------------------------------------------
#
# Map NetType key in API_REFERENCE → dotted path of the canonical driver
# class to introspect. Add new entries here as new drivers are added.
# ``Debug`` is intentionally absent: it has no Net subclass (the debug
# API is procedural functions in box/lager/debug/api.py).

_DRIVER_CLASSES: dict[str, str] = {
    # ``PowerSupply`` and ``Battery`` are deliberately absent. Net.get() hands
    # back a ``Net`` whose __getattr__ goes to a per-instrument function mapper
    # (``nets/mappers``), and only then to the driver. The mapper shadows the
    # driver: a supply's ``voltage()`` is a measured read that takes no
    # argument, while ``SupplyNet.voltage(value)`` sets it. Introspecting the
    # ``SupplyNet`` / ``BatteryNet`` driver classes advertised that calling
    # convention, and dropped ``set_voltage``/``power``/``is_ocp``. The curated
    # lists above are checked against every instrument family by
    # test/mcp/unit/test_api_reference_supply_battery.py.
    "ELoad":          "lager.power.eload.eload_net.ELoadNet",
    "GPIO":           "lager.io.gpio.gpio_net.GPIOBase",
    "ADC":            "lager.io.adc.adc_net.ADCBase",
    "DAC":            "lager.io.dac.dac_net.DACBase",
    "UART":           "lager.protocols.uart.uart_net.UARTNet",
    "SPI":            "lager.protocols.spi.spi_net.SPINet",
    "I2C":            "lager.protocols.i2c.i2c_net.I2CNet",
    "Thermocouple":   "lager.measurement.thermocouple.thermocouple_net.ThermocoupleBase",
    "DMM":            "lager.measurement.dmm.dmm_net.DMMNet",
    "BleSniffer":     "lager.protocols.ble_sniffer.ble_sniffer_net.BleSnifferNet",
    "WattMeter":      "lager.measurement.watt.watt_net.WattMeterBase",
    "EnergyAnalyzer": "lager.measurement.energy_analyzer.energy_analyzer_net.EnergyAnalyzerBase",
    # USBNetWrapper is what ``Net.get(name, NetType.Usb)`` returns and what a
    # test script actually calls (zero-arg ``enable()``/``disable()``/...).
    # Do NOT point this at usb_net.USBNet: that is the backend hub-controller
    # ABC whose methods take ``(net_name, port)``, so introspecting it hands
    # agents a calling convention the wrapper rejects.
    "Usb":            "lager.automation.usb_hub.usb_net_wrapper.USBNetWrapper",
    "Router":         "lager.protocols.mikrotik.router.MikroTikRouter",
    "Hsm":            "lager.security.hsm.hsm_net.HsmBase",
    "Id":             "lager.nets.id_net.IdNet",
    "Solar":          "lager.power.solar.solar_net_wrapper.SolarNetWrapper",
    "Arm":            "lager.automation.arm.rotrics.Dexarm",
    "Webcam":         "lager.automation.webcam.webcam_net_wrapper.WebcamNetWrapper",
    "Audio":          "lager.automation.audio.audio_net_wrapper.AudioNetWrapper",
    # The Wifi NET TYPE, which gates one DUT's internet access through an Asus
    # router's parental controls. Not the box's own wifi interface.
    "Wifi":           "lager.protocols.wifi.router.Wifi",
    # ``Analog`` and ``Logic`` are deliberately absent, for the same reason as
    # ``Debug``: Net.get() hands back a bare ``Net`` whose ``__getattr__``
    # forwards to the instrument over RPC, so there is no driver class to read.
    # Introspecting the mapper instead would REPLACE the curated list above with
    # the nine undocumented helpers that happen to be defined locally.
}

# Methods we never want to expose to agents (private, dunder, base-class
# plumbing, abstract decorator artifacts, etc.)
_INTROSPECT_SKIP = {
    "from_dict", "to_dict", "register", "unregister",
}


def _import_class(dotted: str) -> Any:
    mod_name, _, cls_name = dotted.rpartition(".")
    mod = __import__(mod_name, fromlist=[cls_name])
    return getattr(mod, cls_name)


def _introspect_methods(cls: Any) -> list[dict]:
    """Walk a driver class and return a structured method list.

    Skips private/dunder methods, things in ``_INTROSPECT_SKIP``, and any
    member that doesn't carry a usable signature.
    """
    out: list[dict] = []
    for name, member in inspect.getmembers(cls, predicate=inspect.isfunction):
        if name.startswith("_") or name in _INTROSPECT_SKIP:
            continue
        try:
            params = inspect.signature(member)
            # Drop the leading "self" param for agent-facing display
            kept = [p for p in params.parameters.values() if p.name != "self"]
            sig = f"{name}({', '.join(str(p) for p in kept)})"
            if params.return_annotation is not inspect.Signature.empty:
                ret = params.return_annotation
                ret_str = ret if isinstance(ret, str) else getattr(ret, "__name__", str(ret))
                sig += f" -> {ret_str}"
        except (TypeError, ValueError):
            sig = f"{name}(...)"
        doc = inspect.getdoc(member) or ""
        desc = next((ln.strip() for ln in doc.splitlines() if ln.strip()), "")
        out.append({"name": name, "sig": sig, "desc": desc})
    out.sort(key=lambda m: m["name"])
    return out


def _apply_introspection() -> None:
    """For every NetType with a known driver class, replace the hand-written
    ``methods`` list with the introspected one. Failures fall back to the
    hand-written list and emit a warning."""
    for net_type, dotted in _DRIVER_CLASSES.items():
        if net_type not in API_REFERENCE:
            logger.warning(
                "api_reference: %s in _DRIVER_CLASSES but not in API_REFERENCE",
                net_type,
            )
            continue
        try:
            cls = _import_class(dotted)
        except Exception as e:
            logger.warning(
                "api_reference: introspection failed for %s (%s); "
                "falling back to hand-written methods. Error: %s",
                net_type, dotted, e,
            )
            continue
        methods = _introspect_methods(cls)
        if methods:
            API_REFERENCE[net_type]["methods"] = methods
            API_REFERENCE[net_type]["source_module"] = dotted


_apply_introspection()


def get_reference_for_type(net_type: str) -> dict | None:
    """Look up API reference by net_type string or NetType enum name.

    Accepts both the raw net_type from saved_nets (e.g. "power-supply",
    "spi", "gpio") and the NetType enum name (e.g. "PowerSupply", "SPI").
    Roles and their aliases resolve through the one net-type table in
    ``engine.net_types``; an enum name is looked up as written, so a type
    with no entry of its own (``PowerSupply2Q``) is not answered with a
    neighbour's under the enum's name.
    """
    from ..engine.net_types import reference_key

    key = reference_key(net_type) or net_type
    return API_REFERENCE.get(key)


def list_supported_types() -> list[str]:
    """Return the list of NetType names with API reference entries."""
    return sorted(API_REFERENCE.keys())
