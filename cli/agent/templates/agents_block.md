## Lager hardware benches

This project tests hardware on a Lager box with the `lager` CLI. Before you
run any `lager` command, read the full guide: the `lager` skill, or
`lager agent guide`.

- Name the box on every command: `--box NAME`, or set `LAGER_BOX`. Write
  `--box NAME` out in each command; zsh does not split options kept in a variable.
- Set `LAGER_OUTPUT=json`. Results are one JSON object on stdout; failures are
  `{"error": {"code", "exit_code", "problem", "fixes"}}` on stderr.
- Never run a command that waits forever: bound `lager uart` with
  `--duration`/`--until`, and `lager python` with `--timeout`. Never run
  `tui`, `terminal`, `ssh`, or `--interactive`.
- Each command's `--help` ends with its safety class. `read` runs freely:
  `lager boxes`, `hello`, `id`, `nets`, `supply NET state`, `adc`,
  `debug NET status`.
- Ask the human before anything `actuate` or `admin`: power, flash, erase,
  reset, `debug memrd` (it can halt or reboot the target), bus writes, `uart --send`, USB power, scope start, arm moves,
  `lager python` scripts, and any change to nets, boxes or box config. Add
  `--yes` only after approval, and only where the command has it.
- A request for one specific action approves that action only. A step it
  needs first (such as `scope NET stream start`) needs its own approval.
- USB power (`usb NET disable`, `usb NET cycle`): ask even when the human
  asked for it, and say what the nets show on that port.
- If `lager nets` has no net of the role a request needs (no `uart` net for
  a serial console), say so and stop. Do not probe with a bare command. Run
  `lager instruments` only when `nets` does not answer: its scan can write to
  serial ports.
- These rules are advice. What is enforced: `LAGER_READ_ONLY=1`, which
  refuses every command that is not a read, and the box's bench policy, if a
  human set one (`policy.mode` in `lager hello --box BOX --json`).
- Exit codes: 2 usage, 3 not found, 4 unreachable, 5 timeout, 6 locked (tell
  the human), 7 declined, 8 needs approval, 10 refused by `LAGER_READ_ONLY`
  (tell the human to run it in their own shell; never unset it), 11 refused
  by the bench policy or a net's safety limits (report the rule; do not work
  around it), 12 bench
  fault (an instrument or probe failed, not the firmware; report it).
- With `LAGER_AGENT_ID` set, each agent session holds the box under its own
  name and waits up to 600 s for another holder instead of exiting 6.
- Start on an unknown box with `lager id --box BOX --json` inside the
  project's repository: it names the bench and DUT and says if the nets match.
  `lager id export --box BOX` writes their pinned folders; read those, and never
  check out a pinned revision. Never add `--force` to `lager nets apply`
  without asking: it replaces and deletes nets.
- Workflow: `lager boxes --json`, `lager id --box BOX --json`, `lager nets
  --box BOX --json`, then write a script and run `lager python test.py --box
  BOX --timeout 300`.

Every command and its safety class: `lager agent guide --topic commands`.
