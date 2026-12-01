- **A net command that fails on the box is a JSON error envelope too.** With
  `--output json`, `LAGER_OUTPUT=json`, or the command's own `--json` flag, an
  instrument the box cannot open, a value it rejects, or a box that does not
  answer prints the envelope on stderr instead of a plain `Error:` line. The
  exit code names the failure: 3 for a net the box does not have, 2 for a
  value or action it rejects, 9 for a role the box image does not support, 4
  for a box that cannot be reached, and 5 for a timeout. Text output is
  unchanged.

- **More set-or-read commands count as reads under `LAGER_READ_ONLY=1`.**
  `lager dac <net>`, the `lager battery` settings (`soc`, `voc`, `mode`,
  `model`, `capacity`, `current-limit`, `ocp`, `ovp`, `batt-full`,
  `batt-empty`), `lager eload <net> cc|cv|cr|cp`, and `lager scope <net>
  acquire|roll|trigger holdoff` now run when no value is given, because they
  only read. `lager solar` stays refused: the box turns the simulator on even
  to read it.
