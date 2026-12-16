- **GW Instek PEL-3000 and PEL-3000E electronic loads.** Connected over USB,
  the load is listed by `lager instruments`, can be saved as an `eload` net,
  and works with every `lager eload` command and the `NetType.ELoad` Python
  API; `lager eload NET state` also shows its Von and any active protection
  condition. The Python API adds `von()`, `von_latch()`, `current_range()`,
  `protection_status()` and `errors()`, lager never resends a mode the load is
  already in (a mode change turns its input off), and `cr` fails when the load
  sets CR to open for a resistance it cannot set. A box needs a software
  update to use it.
- **`lager eload NET range [high|low]` for a PEL-3000.** It sets or reads the
  current range; the Low range gives finer resolution and accuracy at low
  currents. It refuses while the input is on, and prints the CC setting the
  new range brings back, since each range keeps its own.
- **`lager eload NET von [VALUE] [--latch|--no-latch]` for a PEL-3000.** It
  sets or reads Von, the input voltage at which the load starts to sink, and
  its latch.
- **`trip_status()` for a PEL-3000 in the Python API.** One call returns the
  input state, the protection conditions active now and those latched since
  the previous call, and the measured current and voltage. A test that relies
  on the load staying on can poll it.
- **`lager eload NET enable` and `lager eload NET disable`.** These turn the
  load input on and off. They ask first unless given `--yes`, and take
  `--json`. Box software from 0.62.0 already supported them; the CLI had no
  command for them.
