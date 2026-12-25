# Lager Python API (for `lager python` scripts)

A script that `lager python test.py --box BOX` runs executes **on the box**.
It reaches each net by name. Get the net names from `lager nets --box BOX --json`.

```python
from lager import Net, NetType

net = Net.get('NET_NAME', type=NetType.PowerSupply)
```

`Net.list_saved()` returns the saved nets as dicts (`name`, `role`, and the
metadata). A name that does not exist raises `lager.InvalidNetError`.

`Net.metadata('NET_NAME')` returns what the bench says about a net (`purpose`,
`dut_connection`, `test_hints`, and the `safety_limits` the box enforces), and
`lager.bench.dut()` returns the DUT description (`name`, `mcu`, `firmware`,
`subsystems`, ...), both as read-only dataclasses.

The full reference for each type is at
`https://docs.lagerdata.com/source/reference/python/<page>`, where `<page>`
is the name in brackets below.

## Rules for scripts

- Turn off what you turned on, in `finally`: supplies, batteries, loads,
  USB ports, GPIO outputs.
- Fail with `assert` or `sys.exit(1)`. The script's exit code is the
  command's exit code.
- Print a short result line (`PASS ...` / `FAIL ...`). stdout comes back as
  the command's output.
- Keep each value inside the net's `test_hints`.
- `from lager import record_value, output_dir`: `record_value('key', value)`
  adds a fact to the run record. Files written to `output_dir()` come back
  with `lager python --download`.

## Net types and their main methods

| NetType | Methods | Page |
|---------|---------|------|
| `PowerSupply` | `set_voltage(v)`, `set_current(a)`, `enable()`, `disable()`, `voltage()`, `current()`, `power()` (measured), `voltage_setpoint()`, `current_setpoint()`, `state()`, `set_ocp(a)`, `set_ovp(v)`, `is_ocp()`, `is_ovp()`, `clear_ocp()`, `clear_ovp()` | `supply` |
| `Battery` | `set_mode_battery()`, `soc(pct)`, `voc(v)`, `capacity(ah)`, `current_limit(a)`, `enable()`, `disable()`, `terminal_voltage()`, `current()`, `print_state()` | `battery` |
| `ELoad` | `mode(m)`, `current(a)`, `voltage(v)`, `resistance(ohm)`, `power(w)`, `enable()`, `disable()`, `measured_voltage()`, `measured_current()`, `measured_power()` | `eload` |
| `Debug` | `connect()`, `flash(path)`, `erase()`, `reset()`, `halt()`, `read_memory(address, length)`, `rtt(channel)` (with `read_until(pattern, timeout)`), `console(channel)` (`expect`, `lines`), `disconnect()`, `status()` | `debug` |
| `GPIO` | `input()`, `output(0 or 1)`, `wait_for_level(level, timeout=s)` | `gpio` |
| `ADC` | `input()` (volts) | `adc` |
| `DAC` | `output(v)`, `get_voltage()` | `dac` |
| `I2C` | `scan()`, `read(address=, num_bytes=)`, `write(address=, data=[...])`, `write_read(address=, data=[...], num_bytes=)`, `config(...)` | `i2c` |
| `SPI` | `read(n_words=)`, `write([...])`, `read_write([...])`, `transfer(n_words=, data=[...])`, `config(...)` | `spi` |
| `UART` | `console.expect(regex, timeout=)`, `console.lines(since=)`, `console.send(text)` (the shared box capture: other readers keep working); `connect(baudrate=...)` returns a pyserial port: `write()`, `readline()`, `close()` | `uart` |
| `Usb` | `enable()`, `disable()`, `toggle()`, `cycle()`, `state()`, `recover()` | `usb` |
| `Analog` (scope) | `enable()`, `disable()`, `start_capture()`, `start_single_capture()`, `stop_capture()`, `measurement.frequency()`, `measurement.voltage_peak_to_peak()`, ... | `scope` |
| `WattMeter` | `read()`, `read_voltage()`, `read_current()`, `read_all()` | `watt` |
| `EnergyAnalyzer` | `read_energy()`, `read_stats()` | `energy` |
| `Thermocouple` | `read()` | `tc` |
| `DMM` | `measure(...)` | `dmm` |
| `Audio` | `level(duration, band)`, `noise_floor(duration, band)`, `is_sound_present(...)`, `detect(...)`, `wait_for_sound(...)`, `wait_for_silence(...)`, `spectrum(duration, band, peaks)`, `spectrogram(duration, band)`, `record(duration)` (levels in dBFS; pass `band=(lo_hz, hi_hz)` to isolate a motor's hum; no default threshold) | `audio` |
| `Arm` | `position()`, `move_to(x, y, z)`, `move_relative(dx, dy, dz)`, `go_home()`, `enable_motor()`, `disable_motor()` | `arm` |

Every method of an `actuate` kind (power, flash, writes, motion) changes the
bench. Get the human's approval for the test plan before you run the script.

## Example: flash, power up, check a rail

```python
import sys
from lager import Net, NetType, record_value

dbg = Net.get('SWD', type=NetType.Debug)
psu = Net.get('VDD', type=NetType.PowerSupply)
sense = Net.get('VDD_SENSE', type=NetType.ADC)

psu.set_voltage(3.3)
psu.set_current(0.2)
psu.enable()
try:
    dbg.connect()
    dbg.flash('app.hex')          # sent with: lager python t.py --add-file app.hex
    dbg.reset()
    v = sense.input()
    record_value('vdd_sense_v', v)
    if not 3.1 < v < 3.5:
        print(f'FAIL VDD_SENSE={v:.3f} V')
        sys.exit(1)
    print(f'PASS VDD_SENSE={v:.3f} V')
finally:
    psu.disable()
```
