## Lager hardware benches

This project tests hardware on a Lager box with the `lager` CLI.

- Name the box on every command: `--box NAME`, or set `LAGER_BOX`. Write
  `--box NAME` out in each command; zsh does not split options kept in a variable.
- Set `LAGER_OUTPUT=json`. Results are one JSON object on stdout; failures are
  `{"error": {"code", "exit_code", "problem", "fixes"}}` on stderr.
- Never run a command that waits forever: bound `lager uart` with
  `--duration`/`--until`, and `lager python` with `--timeout`. Never run
  `tui`, `terminal`, `ssh`, or `--interactive`.
- Read freely: `lager boxes`, `hello`, `nets`, `instruments`, `dut show`,
  `supply NET state`, `adc`, `debug NET status`.
- Ask the human before anything that changes the bench: power, flash, erase,
  reset, bus writes, `uart --send`, USB power, arm moves, `lager python`
  scripts, and any change to nets, boxes or box config. Add `--yes` only
  after approval, and only where the command has it. A request for one
  specific action approves that action only.
- Exit codes: 2 usage, 3 not found, 4 unreachable, 5 timeout, 6 locked (tell
  the human), 7 declined, 8 needs approval, 10 refused by `LAGER_READ_ONLY`
  (tell the human; never unset it).
- Workflow: `lager boxes --json`, `lager nets --box BOX --json`,
  `lager dut show --box BOX`, then write a script and run
  `lager python test.py --box BOX --timeout 300`.

Full guide: `lager agent guide`. Every command and its safety class:
`lager agent guide --topic commands`.
