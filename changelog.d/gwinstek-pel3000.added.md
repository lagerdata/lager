- **GW Instek PEL-3000 and PEL-3000E electronic loads.** Connected over USB,
  the load is listed by `lager instruments`, can be saved as an `eload` net,
  and works with every `lager eload` command and the `NetType.ELoad` Python
  API. The load's USB port is a virtual serial port, not USB-TMC; lager finds
  it by the load's USB serial number, so replugging it does not break the net.
  `lager eload NET state` also shows its Von and any active protection
  condition, and the Python API adds `von()`, `von_latch()`,
  `current_range()`, `protection_status()` and `errors()` for it. A box needs
  a software update to use it.
- **`lager eload NET enable` and `lager eload NET disable`.** These turn the
  load input on and off. They ask first unless given `--yes`, and take
  `--json`. Box software from 0.62.0 already supported them; the CLI had no
  command for them.
