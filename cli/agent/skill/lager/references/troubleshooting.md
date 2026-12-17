# Troubleshooting lager failures

Read the error envelope first: `problem` says what failed, `fixes` says what
to run next. This table is for when you need more.

| Exit | `error.code` | Likely cause | Next step |
|------|--------------|--------------|-----------|
| 2 | `usage` | A wrong option, or no box selected | `lager <command> --help`. Pass `--box NAME` or set `LAGER_BOX` |
| 3 | `not_found` | A box name not in `~/.lager`, or a net name not on the box | `lager boxes --json`, `lager nets --box BOX --json`. Use the exact name |
| 4 | `unreachable` | The box is off, on another network, or its service is down | `lager hello --box BOX --json`. If it fails, tell the human: check power, network, VPN |
| 5 | `timeout` | The box is slow or starting, or `uart --until` saw no match | Retry once after a few seconds. For `--until`, check the pattern and the baud rate |
| 6 | `locked` | Another person or CI job holds the box | Tell the human who holds it (`lager boxes --json`, `locked_by`). Never run `boxes unlock --force` |
| 7 | `declined` | The human answered "no" | Do not retry the action |
| 8 | `confirmation_required` | The command asks before it acts | Ask the human. Run it again with `--yes` only after approval |
| 9 | `not_supported` | The box version or the instrument cannot do it | `lager hello --box BOX --json` for the version. Tell the human; `lager update` is theirs to run |
| 10 | `read_only` | `LAGER_READ_ONLY` is set and the command is not a read | Do not unset it. Tell the human the exact command you need and why |
| 11 | `policy_denied` | The box's bench policy or a net's safety limits refused the action (`rule` says why: protected net, not in the envelope, invalid policy, or a `safety_*` limit) | Do not retry or work around it. Tell the human the rule, the net and the action |
| 1 | `failure` | Anything else | Read `problem` and `cause`. Run with `lager --debug` for the full detail |

## Common situations

- **`lager` prints help and exits 0 with no command.** That is normal with no
  terminal. Give it a command.
- **A net exists but a command says it is the wrong type.** Each command
  works on one role. `lager nets --box BOX --json` shows each net's `role`.
- **`lager python` exits with a code that is not in the table.** That is the
  script's own code. Read the script's output. A JSON envelope on stderr
  means lager failed before or after the script.
- **`lager python` exits 124 or 137.** `--timeout` ended the script.
- **`lager python` exits 255.** The box dropped the stream before the script
  ended. Check `lager hello`, then run again.
- **A UART read shows nothing.** Check the baud rate (`--baudrate`), and that
  the DUT is powered. Use `--duration` so the read ends.
- **The box version and the CLI version differ.** `lager boxes --json` shows
  each box's `status`. A `needs update` box can fail new commands. Tell the
  human. Updating a box is an `admin` action.
