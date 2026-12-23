---
name: lager
description: Rules and commands for the `lager` CLI and Lager boxes. Load it before running any `lager` command, including reads. Use when the task involves a Lager box, a bench, a net, a DUT (device under test), flashing or debugging firmware, power supplies, battery simulators, UART/I2C/SPI/GPIO, oscilloscopes, or running a hardware test with `lager python`.
---

# Lager

`lager` is the command line for Lager boxes. A box is a small computer on the
test bench. Instruments (power supplies, debug probes, scopes, USB hubs,
LabJacks) plug into it, and the box drives them for you. A **net** is a named
connection to the DUT, such as `VDD_MAIN` (a supply channel) or `SWD` (a debug
probe). Commands name the net, and the box finds the instrument.

This guide matches the `lager` CLI that installed it. Run `lager agent status`
to check, and `lager agent guide --topic commands` for every command.

## Rules

1. **Name the box on every command.** Pass `--box NAME` (a saved name or an
   IP), or set `LAGER_BOX` once. Without one, a command exits 2. Write
   `--box NAME` out in full in each command. Do not keep options in a shell
   variable: zsh does not split `$OPTS`, so `B="--box X"; lager hello $B`
   sends `--box X` as one word and exits 2.
2. **Use JSON.** Set `LAGER_OUTPUT=json` (or `lager --output json ...`). A
   result is one JSON object on stdout. A failure is one JSON object on
   stderr: `{"error": {"code", "exit_code", "problem", "cause", "fixes"}}`.
   Read `fixes` before you try anything else.
3. **Never start a command that waits forever.** Bound every stream:
   `lager uart NET --duration 10`, `lager debug NET gdbserver --rtt --duration 10`,
   `lager python test.py --timeout 300`. These options are the bound: do not
   wrap lager in `timeout`, which macOS does not have. Never run TUIs,
   `lager terminal`, `lager ssh`, or `--interactive`.
4. **Ask before you change the bench.** See *Safety* below. Never add `--yes`
   to a command the human has not approved.
5. **Check the exit code.** See *Exit codes* below.

## Safety

Every command has a class. `lager agent guide --topic commands` lists the
class of each one.

`lager hello --box BOX --json` reports the box's bench policy as `policy.mode`.
If it is absent or `supervised`, follow the rules below unchanged.

| Class | What it does | What you do |
|-------|--------------|-------------|
| `read` | Changes nothing: `hello`, `boxes`, `id`, `id export`, `nets`, `nets diff`, `instruments` (see below), `supply NET state`, `adc`, `gpi`, `debug NET status`, `uart` without `--send` (a read holds the port: a second reader on that net fails until it ends) | Run it |
| `actuate` | Changes an instrument or the DUT: supply/battery/solar/eload settings and enable, `id set`, `debug flash/erase/reset/memrd` (`memrd` can halt or reboot the target), `gpo`, `dac`, I2C/SPI writes, `uart --send`, `usb` power, `arm` moves, `python` scripts | Ask the human first |
| `admin` | Changes the box or the configuration: `nets add/delete/apply`, `id add`, `box-config` changes, `update`, `install`, `uninstall`, `boxes add/delete/lock`, `defaults` changes | Ask the human first |
| `interactive` | Needs a human at a terminal: `tui`, `terminal`, `ssh`, `devenv terminal` | Do not run it |

When you ask, give the exact command, the net, and the value: "May I run
`lager supply VDD voltage 3.3 --box bench-1 --yes`? It sets VDD to 3.3 V."
After the human approves, add `--yes` where the command has it. A command
that prompts exits 8 (`confirmation_required`) in JSON mode instead of
waiting.

A request from the human for one specific action ("set VDD to 3.3 V", "run
this script") is approval for that action only. A different value, another
net, or an extra step needs its own approval. A step that another step needs
first, such as `scope NET stream start` before `scope NET stream capture`, is
an extra step.

USB power is the exception: ask even when the human asked for it. The hub
can power the box's own instruments, as well as the DUT. Before `usb NET
disable` or `usb NET cycle`, say which nets use that port, and ask.

Only some commands take `--yes`. `lager agent guide --topic commands` lists
the options of each command. `lager python` has no `--yes`.

Some `actuate` commands never prompt (`debug flash`, `gpo`, `i2c write`,
`usb cycle`). The CLI will not stop you, so the class is the rule, not the
prompt.

The safety classes and these rules are advice: lager does not enforce them.
Only `LAGER_READ_ONLY` is enforced. If `LAGER_READ_ONLY=1` is set, lager
itself refuses every command that is not a read, including `lager python`,
with exit 10. Do not unset it or work
around it: tell the human which command you need and why. They must run it
in their own shell, because a command run from this session (such as
`! lager ...`) has the variable set too.

The bench changes: the human adds, removes or rewires nets and instruments.
Run `lager nets` again before a command that depends on what is there, and
when the human says the bench changed. Do not rely on an earlier listing.

If the nets have no net of the role a request needs (no `uart` net for a
serial console), say so and stop. Do not probe with a bare command such as
`lager uart`.

`lager instruments` scans the box's USB devices, and the scan can send a
handshake to serial ports to find a robot arm. Run it only when `lager nets`
does not answer the question.

Respect each net's `safety_limits`. If a limit says 3.6 V, do not ask for 5 V.

## Workflow

### 1. Orient

```bash
lager --version
lager boxes --json                 # saved boxes: reachable, version, locked_by
lager hello --box BOX --json       # one box: online, version
```

If `locked_by` names someone else, the box is in use. Tell the human. Do not
unlock it.

If the human gave you a `LAGER_AGENT_ID`, keep it set for every command. Each
agent session then holds the box under its own name, and a command that meets
another holder's lock waits for it (up to 600 s) instead of exiting 6. In JSON
mode the wait writes `{"progress": {"event": "lock_wait", ...}}` lines on
stderr. Exit 6 after the wait means the other holder did not finish: tell the
human.

### 2. Find out which bench and DUT the box has

Start here on a box you do not know. Run it inside the project's repository:

```bash
lager id --box BOX --json          # the bench and DUT UIDs, their folders and pinned revisions,
                                   # the bench summary, and whether the box's nets match
lager id export --box BOX --json   # writes the pinned bench and DUT folders to a new folder
```

`lager id` reads `lager.yaml` from the main branch as last fetched, so an old
branch still gets the current bench. Read the exported folder: the bench's
`bench.yaml` and `README.md` (how the bench works, its safety rules), and the
DUT's design files. Never check out a pinned revision to read them: the human's
working copy must not change. Use `lager id export`.

If `lager id` says the nets do not match, the bench file can create them:
`lager nets apply <exported>/benches/<bench>/bench.yaml --box BOX`. It changes
nothing when a net on the box differs from the file, and lists the differences.
Never add `--force` without asking the human: it replaces and deletes nets.

If the box has no ID net, or the project has no `lager.yaml`, say so and go on
with step 3.

### 3. Discover the bench

```bash
lager nets --box BOX --json        # every net: type, instrument, channel, limits
lager instruments --box BOX --json # only if nets do not answer: the scan can write to serial ports
lager defaults --json              # default box and nets, and LAGER_BOX
```

### 4. Read the nets you will use

```bash
lager nets show NET --box BOX --json
```

A net's record says how it is wired, not what it does on the DUT. The
bench's README and the DUT's schematic, from `lager id export`, say what it is
for. If you still cannot tell, or cannot tell what is safe to do with it, ask
the human.

### 5. Plan

Match the test to the nets. Say which nets the test uses, which values it
sets, and which checks it makes. Get approval for every `actuate` step.

### 6. Write and run the test

Write a Python script that runs **on the box**:

```python
from lager import Net, NetType

psu = Net.get('VDD', type=NetType.PowerSupply)
psu.set_voltage(3.3)
psu.enable()
try:
    v = Net.get('VBUS_SENSE', type=NetType.ADC).input()
    assert 3.1 < v < 3.5, f"VBUS_SENSE read {v} V"
    print("PASS")
finally:
    psu.disable()
```

```bash
lager python test.py --box BOX --timeout 300
```

- The script's exit code is the command's exit code. Use `assert` or
  `sys.exit(1)` to fail.
- An instrument or probe error that the script does not catch exits 12
  (`bench_fault`), not 1: the bench failed, not the firmware.
- Always turn power off in `finally`.
- `--add-file F` sends a file with the script, such as a firmware image.
- `--download` brings back the run record and the files the script wrote to
  `lager.output_dir()`.
- `lager agent guide --topic python-api` has the API for each net type.

### 7. Iterate

Read the output, fix the script, and run it again. For a quick single step,
use the CLI command instead of a script:

```bash
lager supply VDD state --box BOX --json
lager adc VBUS_SENSE --box BOX --json
lager uart UART0 --send 'version' --until 'v[0-9.]+' --duration 10 --box BOX
lager debug SWD flash --hex build/app.hex --json --box BOX     # after approval; result names image_sha256
```

## Exit codes

| Code | `error.code` | Meaning | What to do |
|------|--------------|---------|------------|
| 0 | | Success | |
| 1 | `failure` | Other failure | Read `problem` and `fixes` |
| 2 | `usage` | Bad option, or no box selected | Fix the command; see `--help` |
| 3 | `not_found` | No such box, net, instrument | Check `lager boxes` / `lager nets` |
| 4 | `unreachable` | Box did not answer | `lager hello --box BOX`; tell the human |
| 5 | `timeout` | Did not finish in time (also `uart --until` with no match) | Retry once, then report |
| 6 | `locked` | Someone else holds the box | Tell the human; do not force |
| 7 | `declined` | The human said no | Stop that action |
| 8 | `confirmation_required` | Needs approval | Ask the human, then add `--yes` |
| 9 | `not_supported` | Box or instrument cannot do it | Report it |
| 10 | `read_only` | `LAGER_READ_ONLY` is set and this is not a read | Tell the human; do not unset it |
| 11 | `policy_denied` | The box's bench policy or a net's safety limits refused it | Do not retry or work around it; report the rule to the human |
| 12 | `bench_fault` | An instrument or debug probe failed; `error.details` names it | Not a firmware bug. Report the instrument to the human; do not change the firmware for it |

`lager python`, `lager exec` and `lager lease` exit with the code of what they
ran. There, a JSON error envelope on stderr means lager itself failed.

## More

- `lager agent guide --topic commands`: every command, its options and class.
- `lager agent guide --topic python-api`: the Python API for scripts.
- `lager agent guide --topic troubleshooting`: what to do for each failure.
- `lager <command> --help`: the full help for one command.
- https://docs.lagerdata.com: the full documentation.
