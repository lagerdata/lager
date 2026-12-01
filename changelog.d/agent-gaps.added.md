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

- **Warnings are JSON lines in JSON mode.** A warning that does not stop the
  command (an older box version, a box that did not answer the lock request
  or the net list, a note from the instrument) prints as one
  `{"warning": {"message", "fixes"}}` line on stderr instead of text.

- **A net command result is JSON in JSON mode.** Commands that printed
  `[OK] <message>`, such as `lager scope <net> acquire` and the other scope
  settings, print the box's result as one JSON object instead.

- **`--help` shows each command's safety class.** It ends with a line such as
  "Safety: actuate. It can change an instrument or the DUT; an agent asks the
  human first.", plus the command's note, so an agent that reads `--help`
  sees the class without the skill.

- **`lager agent install --target claude` also writes the short rules to
  `CLAUDE.md`** (`.claude/CLAUDE.md` in a project, `~/.claude/CLAUDE.md` for
  the user). Claude Code reads that file in every session; it loads a skill
  only when the model chooses to. The block in `CLAUDE.md` and `AGENTS.md`
  now says to ask before USB power even when asked, that a step another step
  needs has its own approval, and to stop when no net has the role a request
  needs.
