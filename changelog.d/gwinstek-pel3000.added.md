- **GW Instek PEL-3000 and PEL-3000E electronic loads.** Connected over USB,
  the load is listed by `lager instruments`, can be saved as an `eload` net,
  and works with every `lager eload` command and the `NetType.ELoad` Python
  API. The load's USB port is a virtual serial port, not USB-TMC; lager finds
  it by the load's USB serial number, so replugging it does not break the net.
  `lager eload NET state` also shows its Von and any active protection
  condition, and the Python API adds `von()`, `von_latch()`,
  `current_range()`, `protection_status()` and `errors()` for it. A box needs
  a software update to use it.
- **`lager eload NET range [high|low]` for a PEL-3000.** It sets or reads the
  current range; the Low range gives finer resolution and accuracy at low
  currents. It refuses while the input is on. Each range keeps its own
  setpoint, so the command prints the CC setting the new range brings back.
  `current_range('LOW')` does the same in the Python API.
- **`lager eload NET von [VALUE] [--latch|--no-latch]` for a PEL-3000.** It
  sets or reads Von, the input voltage at which the load starts to sink, and
  its latch.
- **`trip_status()` for a PEL-3000 in the Python API.** One call returns the
  input state, the protection conditions active now and those latched since
  the previous call, and the measured current and voltage. A test that relies
  on the load staying on can poll it.
- **A PEL-3000 input does not drop when a mode is set again.** The load turns
  its input off on a mode change, so lager does not send a mode the load is
  already in, and refuses a mode change while the input is on.
- **A PEL-3000 resistance it cannot set fails `cr`.** The load reports no
  error for a resistance outside its CR range: it sets CR to open and draws no
  current. `lager eload NET cr` and `resistance()` now read the setting back
  and fail with a message that says so.
- **`lager eload NET enable` and `lager eload NET disable`.** These turn the
  load input on and off. They ask first unless given `--yes`, and take
  `--json`. Box software from 0.62.0 already supported them; the CLI had no
  command for them.
