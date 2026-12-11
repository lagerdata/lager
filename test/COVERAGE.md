# Test Coverage

This document tracks what test coverage exists across all Lager features. It covers the four
test suites: local unit tests, Python API tests, bash integration tests, and MCP tests.

**The per-file inventory tables are checked against disk on every pull request**, by
`tools/check_coverage_counts.py` in the required `static-checks` job. Every test file must have
a row in its section's table, and a row naming a deleted file fails the check. If you add a test
file, add its row in the same change, with a real description. `--fix` drops rows for deleted
files; it never writes a row.

**The run counts and the `(-- N files)` header counts are release-time numbers.** Each release
refreshes them with `python tools/check_coverage_counts.py --counts --fix`. Between releases
they are the numbers of the last release. Do not edit them in a pull request. Each branch that
adds a test changes the same lines, so two such branches conflict.

## What runs in CI

Six workflows run on `pull_request`: `unit-tests.yml`, `static-checks.yml`, `rust-checks.yml`,
`packaging.yml`, `xplat-smoke.yml` and `box-image-pr.yml`, the last only when `box/lager/`
changes. The others run on a schedule, through `workflow_call`, on a tag push, or on manual dispatch.

| Workflow | Trigger | Runner | Gates a PR |
|---|---|---|:---:|
| `unit-tests.yml` | `pull_request`, push to `main`, dispatch | GitHub-hosted `ubuntu-latest` | **Yes** |
| `static-checks.yml` | `pull_request`, push to `main`, dispatch | GitHub-hosted `ubuntu-latest` | **Yes** (the `static-checks` job) |
| `rust-checks.yml` | `pull_request`, dispatch; push to `main` **path-filtered** to `box/oscilloscope-daemon/**` | GitHub-hosted `ubuntu-latest` | **Yes** |
| `packaging.yml` | `pull_request`, push to `main`, dispatch | GitHub-hosted `ubuntu-latest` | **Yes** |
| `xplat-smoke.yml` | `pull_request`, push to `main`, dispatch | GitHub-hosted `macos-latest`, `windows-latest` | **Yes** |
| `box-image-pr.yml` | `pull_request`, path-filtered to `box/lager/**` | GitHub-hosted `ubuntu-latest` | No (path-filtered, so not a required context) |
| `integration-tests.yml` | `workflow_call`, dispatch | self-hosted `lager-bench` | No (disabled) |
| `update-regression.yml` (Bench: Box Lifecycle) | `workflow_call`, dispatch | self-hosted `lager-bench` | No (disabled) |
| `nightly-bench.yml` | nightly schedule, push of a `v*` tag, dispatch | orchestrator | No (disabled) |
| `bench-extended.yml` | weekly schedule, dispatch | self-hosted `lager-bench` | No (disabled) |
| `bench-watchdog.yml` | schedule every 6 hours, dispatch | GitHub-hosted `ubuntu-latest` | No (disabled) |

`nightly-bench.yml` reaches the other two bench workflows above it through `workflow_call`, so
neither of those carries a `schedule` or `push` trigger of its own.

The hardware bench (`MASTER`) was retired on 2026-11-02, and all five bench workflows are
disabled. Until a new bench exists, no suite in this file runs on hardware. Each "nightly" or
"weekly" entry below describes the coverage that the bench gave up to that date.

A job only *blocks* a merge once its status context is listed in branch ruleset 14535039.
Sixteen contexts are: the six `unit (...)` jobs, `static-checks`, the four `compat (...)` jobs,
`packaging`, `mcp-extra`, `rust (oscilloscope-daemon)`, and the two `xplat (...)` jobs. The
`coverage` and `pip-audit` contexts are not, and neither is `CodeQL`.

`unit-tests.yml` runs six matrix jobs, each in its own pytest process, on Python 3.11. The
counts are those of the last release; each job's log on a pull request has the current
number.

| Job (status context) | Path | Tests |
|---|---|---:|
| `unit (cli)` | `test/unit/cli/` | 6050 (+2 xfailed) |
| `unit (box)` | `test/unit/box/` | 7080 (+17 skipped) |
| `unit (measurement)` | `test/unit/measurement/` | 107 |
| `unit (blufi)` | `test/unit/blufi/` | 99 |
| `unit (mcp)` | `test/mcp/unit/` | 431 |
| `unit (root)` | `test/unit/test_*.py`, `test/unit/tools/` | 408 (+1 skipped) |
| | **Total gated** | **14175** |

Each suite gets its own job, because the suites need incompatible `sys.modules` states for the
name `lager`. Each suite's `conftest.py` sets up `sys.modules` before its first import of `lager`.
A second suite in the same process inherits that state instead of building its own.

`unit-tests.yml` also runs a **`compat (pyX.Y)`** job covering the other versions `cli/setup.py`
advertises. It runs all six suites sequentially, one process per version.

`cli/setup.py` declares `python_requires=">=3.10"` and lists 3.10 through 3.14. Coverage today:

| Version | Status |
|---|---|
| 3.10 | `compat (py3.10)` |
| 3.11 | the six `unit (...)` jobs |
| 3.12 | `compat (py3.12)` |
| 3.13 | `compat (py3.13)` |
| 3.14 | `compat (py3.14)` |

**Every advertised version is now covered.** 3.13 and 3.14 were previously absent because
`box/lager/python/service.py` imported `cgi`, which PEP 594 removed in 3.13. Pytest failed to
collect the box suite there, and the box's python service did not start on 3.13 at all.
That file now parses multipart with `werkzeug.sansio.multipart` and `cgi` no longer appears
anywhere in the tree.

`static-checks.yml` covers what pytest cannot reach:

| Check | Scope | Baseline when added |
|---|---|---|
| `bash -n` | every shell script under `test/ tools/ box/ cli/deployment/` | clean |
| `shellcheck -S warning`, excluding `SC2034,SC2320,SC2155,SC2164,SC2046` | the same scripts as `bash -n` (`box/` and `cli/deployment/` were added after `test/ tools/`) | clean. Pinned to `shellcheck-py==0.11.0.1`, not the runner image's binary. See below for what the exclusions cost. |
| `compileall` | every `.py` in `cli/ box/ test/ tools/` | clean |
| `pytest --collect-only` | `test/mcp/integration/` | 8 tests collect (the same 8 are run in `unit-tests.yml`'s `mcp-extra` job) |
| `ruff --select E9,F63,F7,F82` | `cli/ box/ test/ tools/` | clean (default ruleset would be ~6300) |
| `coverage` | all six unit suites | ~38%, reporting only, no threshold |

### Rust: `rust-checks.yml`

`box/oscilloscope-daemon` is Rust, and until this workflow **no job in this repo referenced
cargo**. That crate is not a side project. `docker/start-services.sh` launches it on box boot
whenever the binary is present. It drives the PicoScope through the vendor SDK's FFI, so it is
runtime code on customer hardware.

It binds loopback only (`127.0.0.1:8085` plus a Unix socket) and is reached from outside
through the box HTTP server's relay on `:9000`. When this job was added it published
QUIC/WebTransport listeners on 8082-8084 directly; that is gone.

The gap was not theoretical. Dependabot PR #172 bumped 20 crates across 22 breaking-version
boundaries and showed a **green tick from twelve checks**. It then failed to compile in 74
places, because all twelve checks were Python. It broke two ways independently:

- `bindgen` 0.69 -> 0.72 made the generated PicoScope FFI bindings unparseable (70 errors)
- `tungstenite` 0.20 -> 0.30 changed `Message::Text` to take `Utf8Bytes` instead of `String`
  (4 errors, at `daemon/src/websocket/handlers.rs:324,385,390` and
  `daemon/src/webtransport/handlers.rs:297`) -- source edits Dependabot cannot make

| Check | Baseline when added |
|---|---|
| `cargo check --workspace --all-targets --locked` | clean |
| `cargo metadata --locked` (lockfile in sync with manifests) | clean |
| `cargo clippy -A clippy::all -W clippy::correctness -D warnings` | 0 findings (full default ruleset is 22) |
| The same clippy, and `cargo test`, built with only `libps2000` and with everything but it | clean |
| `cargo audit` | 0 vulnerabilities, 3 allowed warnings |
| `cargo fmt --check` | **48 files differ -- reported to the job summary, not gated** |

`cargo check` rather than `cargo build`: it type-checks the workspace without linking, which is
what catches API breaks without resolving every link-time symbol.

It still needs the **PicoScope SDK** on the runner. `daemon/build.rs` runs bindgen against the
PicoTech headers, and with no family's headers installed the build script fails, so nothing
downstream is checked. The first run of this workflow failed exactly there
(`wrapper.h:2:10: fatal error: 'ps2000.h' file not found`).

The headers are deliberately **not** in this repo: PicoTech licenses them rather than selling
them and limits redistribution, which a public repo cannot honour. `build.rs` looks for them first in
`picoscope/include/<family>/` at the repo root, for a local unpack of the SDK. It then falls
back to `/opt/picoscope/include/<family>/`, where the PicoTech packages install them.
`LAGER_PICOSCOPE_INCLUDE` replaces both with one directory.

`build.rs` builds each family whose headers it finds and leaves the others out, with a cargo
warning that names each one. A box often has only the family its scope needs, such as
`libps2000` alone for a 2204A. A checkout with no family's headers fails the build with a
message that says where to put them. It does not build a daemon that cannot talk to any scope.

The job installs `libps2000`, `libps2000a`, `libps3000a`, `libps4000a`, `libps5000a` and
`libps6000a` from PicoTech's Debian repo, which `build_daemon.sh` also uses to set up a box.
It then asserts that every header `build.rs` opens is present. Without it, a missing header
leaves that family out of the build, and every check skips its code with no error.
`libps6000a` is there for its headers alone: `libps3000a`'s `PicoDeviceStructs.h` includes
`PicoConnectProbes.h`, which PicoTech ships under the 4000a and 6000a families rather than with
3000a.

Clippy and the tests then run twice more, each time with part of the SDK.
`LAGER_PICOSCOPE_INCLUDE` points `build.rs` at `libps2000` alone, as on a box set up for a
2204A, and then at everything except `libps2000`. Each family's code compiles only with its
headers, so these builds reach code paths that the full build never compiles. The first leaves
out every modern family, and the second leaves out the legacy driver.

That makes the job depend on an external apt host. If `labs.picotech.com` proves flaky, split the
job so the SDK-free `protocol` crate keeps gating while the daemon check degrades to advisory.

The toolchain is pinned to 1.95.0, for the same reason `shellcheck` is pinned in
`static-checks.yml`. The clippy and audit baselines were measured against a known version. A
move of `stable` will turn this red with no change in the repo.

**`cargo audit` is not redundant with Dependabot.** Dependabot reads the GitHub Advisory
Database; RustSec advisories reach it only once imported. Adding this check surfaced
`RUSTSEC-2026-0204` (invalid pointer dereference in `crossbeam-epoch` 0.9.18) at a moment when
Dependabot reported **zero** open alerts. It is fixed in the same change that added the workflow,
so the step starts clean.

Three advisory *warnings* remain and do not fail the build, because none of them has a fixed
version to move to. They are `rustls-pemfile` unmaintained (`RUSTSEC-2025-0134`, two versions in
the graph) and `anyhow` unsound `Error::downcast_mut` (`RUSTSEC-2026-0190`). Add
`--deny warnings` once they clear.

The `pull_request` trigger is **not path-filtered**. The job detects rust changes itself,
through a merge-base diff of `box/oscilloscope-daemon/` and the workflow file. It succeeds
through a skip when nothing rust-side changed, so it always reports, and it IS a required
context. A Python-only PR pays ~20 seconds of checkout+detect.

The job also runs `cargo test --workspace`. That is trivially green until the workspace gains
its first test, at which point the gate exists with no workflow change. On push to main the job
also runs a release-profile compile smoke, and uploads the binary as an artifact. That is NOT a
ship artifact: `build_daemon.sh` still hand-builds the deployed daemon against the box's own
OS.

### What CI does NOT run

| Area | Size | Why not |
|---|---|---|
| `test/api/` | 87 scripts | Needs real hardware. The bench workflows run 28: 15 by name (4 of them, the Keithley supply and battery steps, only while the `KEITHLEY_PRESENT` repo variable is `true`), plus 6 LabJack ADC/DAC, 4 GPIO and 3 USB-port scripts run in loops. The other 59 execute nowhere -- though all are syntax-checked. |
| `test/integration/` | 42 bash scripts | Needs a real box and instruments. **18 execute.** 14 run nightly via `integration-tests.yml`: `communication/debug.sh`, `communication/jlink_script.sh`, `communication/radios.sh`, `communication/uart.sh`, `peripherals/arm.sh`, `infrastructure/box_ops.sh`, `infrastructure/deployment.sh`, `infrastructure/devenv.sh`, `power/supply.sh`, `power/multichannel_supply.sh`, `io/labjack.sh`, `io/usb202.sh`, `usb/acroname.sh` and `usb/usb.sh`. 4 run weekly via `bench-extended.yml`: `nets`, `box_config`, `generic`, and `power/battery.sh` (only while `KEITHLEY_PRESENT` is `true`). The other 24 are syntax-checked and shellchecked but never executed. |
| `test/mcp/integration/` | 1 file | Now RUN, not just collected, by the required `mcp-extra` job: `test_agent_loop.py` builds its bench in-process from dicts and needs no box. Not counted in the `unit (...)` totals above. |
| `test/manual/` | 2 bash scripts, 1 Python report, 1 browser client | Operator-driven. The bash scripts are syntax-checked only. `box_lager_import_report.py` prints an import report and has no `assert` statements, so its name keeps pytest from collecting it. Run it directly. |

Known gaps in the gate itself, in rough priority order:

- **Operating systems.** The unit suites run on `ubuntu-latest` only, and six `cli/` modules
  branch on platform. `xplat-smoke.yml` installs the wheel on `macos-latest` and
  `windows-latest` and runs `--version`, `--help` and an import walk, but no unit test runs
  there. The `termios`/`tty` case is fixed and guarded. `websocket_client.py` matches the
  pattern `cli/status.py` already used. `test/unit/cli/test_import_surface.py` simulates the
  missing module with a `meta_path` finder, so the guard runs on Linux. The other platform
  branches are still unexercised.
- **No type checking; dependency scanning is advisory.** There is no mypy/pyright config.
  The `pip-audit` job in `static-checks.yml` scans what CI resolves: cli, the box's MCP
  requirement and the unit-test requirements. It is not a required context. The rest of the
  box runtime resolves unpinned at image-build time and is not audited. **Rust is covered
  in-gate** by `rust-checks.yml`.
- **A merged cargo bump does not patch a deployed box.** No workflow builds
  `box/oscilloscope-daemon`, and `box.Dockerfile` does not copy the binary: it is built by hand
  (`./build_daemon.sh`) and mounted from the host at runtime. Fixing a Rust advisory in the
  lockfile is therefore a source-only fix until someone rebuilds and redistributes the daemon.
- **Ruff is errors-only.** It gates real bugs, not style. That floor was chosen because it was
  already clean, and is meant to ratchet up.
- **Five shellcheck codes are excluded from the gate** -- 90 findings, all in `test/integration/`
  and `test/manual/`. Most of those scripts never execute, but `deployment.sh` (weekly) and
  `jlink_script.sh` (nightly) do, and they carry 8 of the 17 `SC2155` findings. Detailed below; the ~13 captured-then-ignored
  values in that set are the part that matters.

### The excluded shellcheck codes

`shellcheck` moved from `-S error` (0 findings) to `-S warning` minus five codes. Of the 181
findings `-S warning` reported, 91 are fixed:

| Code | Fixed | What it was |
|---|---:|---|
| `SC2069` | 76 | `cmd 2>&1 >/dev/null` sent stderr to the terminal instead of discarding it. Swapped to `>/dev/null 2>&1`; exit status was never affected, so no test outcome changes. |
| `SC2034` | 33 | `for i in ...` loops whose body never reads the counter, renamed to `for _`. |

**A raw finding count is not a backlog size.** Shellcheck reports `SC2034` once per variable name
per scope. A file with five unread `i` loops therefore reports one finding, until you fix it and
the next one surfaces. Fixing 33 loop counters moved the reported count only 45 -> 30, over five
passes. The original "181" was an undercount.

The remaining 90 are excluded by name in `static-checks.yml`. They are excluded there rather than
with inline `# shellcheck disable` comments, because a disable directive **cannot be scoped to a
single variable**. It silences that code for the rest of the file, so ninety inline suppressions
will blind 20 files to everything after them.

| Code | Count | Why still open |
|---|---:|---|
| `SC2320` | 39 | `$?` reads `echo`/`printf`'s status, not the command's. Fixing turns silently-passing checks into real ones. |
| `SC2034` | ~17 | Intentional constants only (BMP280/BME280 register maps, `TEST_DELAY`, a color fallback). The ~13 captured-then-ignored values that used to share this bucket are FIXED -- see below. |
| `SC2155` | 16 | `local x=$(cmd)` masks the command's return value. |
| `SC2164` | 4 | `cd` without `\|\| exit`. |
| `SC2046` | 1 | Unquoted command substitution. |

**The captured-then-ignored values are fixed.** Each was a bench test that computed something and
never checked it. Each one now asserts. Where the capture was setup for logic that was never
written, the change deletes it instead:

- `jlink_script.sh` Test 1.3 asserts `SCRIPT_EXISTS`. Previously **both branches of its `if`
  called `track_test "pass"`**, so the test had no way to report a failure.
- `debug.sh` was rewritten for the current `lager debug` commands. It reads the first 16
  bytes of flash back after each flash, erase and reset. It erases only a target that holds
  the image it will reflash.
- `sensors/thermocouple.sh` 11.1 asserts the `OUTPUT_ORIG` baseline read before drawing any
  case-sensitivity conclusion; `infrastructure/generic.sh` 12.5 uses `DEFAULTS_START` as a
  stale-state guard.
- The `OUTPUT1`/`OUTPUT2` keep-cs captures in both `spi_*_manual.sh` suites are checked for
  non-empty, error-free output (calibration bytes vary by chip, so no exact value is assertable).
- `BACKUP_LAGER_FILE`, `TEST_NET_NAME2`, `BACKUP_FILE` were setup for backup/second-net logic
  that was never written: deleted.

The newly honest checks can legitimately fail on the bench where the old ones cannot, and that
is the point. `SC2034` stays excluded for the intentional constants; retiring it entirely means
per-file disables for those, tracked as a ratchet follow-up.

## Coverage by Domain

Hardware suites only. Several domains marked "No" below do have hardware-free unit coverage in
`test/unit/` -- see the unit inventory.

| Domain | Python API | Bash Integration | MCP |
|--------|:----------:|:----------------:|:---:|
| **Power Supply** | Yes | Yes | Yes |
| **Battery** | Yes | Yes | Yes |
| **Solar** | Yes | Yes | Yes |
| **ELoad** | Yes | Yes | Yes |
| **I2C** | Yes (5 files, 3 backends) | Yes (4 files) | Yes |
| **SPI** | Yes (13 files, 3 backends) | Yes (6 files) | Yes |
| **UART** | Yes | Yes | Yes |
| **BLE** | Yes (4 files) | Yes (scan only) | Yes |
| **BluFi** | Yes | No | Yes |
| **WiFi** | Yes | Yes | Yes |
| **USB Hub** | Yes (8 files) | Yes (3 files) | Yes |
| **Debug/J-Link** | Yes | Yes (2 files) | Yes |
| **ADC** | Yes (3 files) | Yes | Partial |
| **DAC** | Yes (3 files) | Yes | Partial |
| **GPIO (GPI/GPO)** | Yes (7 files) | Yes (4 files) | Partial |
| **Scope** | Yes (5 files) | No | Yes |
| **Logic Analyzer** | No | Yes | Yes |
| **Thermocouple** | Yes (3 files) | Yes | Partial |
| **Watt Meter** | Yes (2 files) | No | Partial |
| **Energy/Joulescope** | Yes (2 files) | No | Partial |
| **Robotic Arm** | Yes | Yes | Yes |
| **Webcam** | Yes | No | Yes |
| **Rotation Encoder** | Yes | No | No |
| **Actuate** | Yes | No | No |
| **Boxes (list/add/del)** | No | Yes | Yes |
| **Nets (list/add/del)** | Yes | Yes | Yes |
| **Defaults** | No | No | Yes |
| **Binaries** | Yes | No | Yes |
| **Pip** | No | No | Yes |
| **Python cmd** | No | Yes | Yes |
| **DevEnv** | No | Yes | No |
| **Logs** | No | No | Yes |
| **SSH** | No | No | No |
| **Exec** | No | No | No |
| **Install/Uninstall** | No | No | No |
| **Update** | No | Partial | No |
| **Hello/Status** | No | No | Partial |

The columns name test assets, not what CI runs. `lager install`, `uninstall` and `update` have
no suite of their own. `update-regression.yml` runs all three against the bench box each
night, with a hardware smoke after each phase. It runs a dry run, a downgrade and an update to
the commit under test. Then it runs the no-op fast path, `--force`, a scoped uninstall, and
installs by tag and by commit.
See "What CI does NOT run" for which assets execute.

## Device Coverage

| Category | Device | Python API | Bash Integration | MCP |
|----------|--------|:----------:|:----------------:|:---:|
| **Power Supply** | Rigol DP821 | 2 files | `supply.sh`, `multichannel_supply.sh` | Yes |
| **Power Supply** | Keithley 2281S | 2 files | — (`supply.sh` refuses it: the driver clamps an out-of-range voltage instead of refusing it) | Yes |
| **Power Supply** | Keysight E36xxx | — | `keysight_supply.sh` | — |
| **Power Supply** | Multi-channel (generic) | — | `multichannel_supply.sh` | — |
| **Battery Simulator** | Keithley 2281S | 2 files | `battery.sh` | Yes |
| **Solar Simulator** | EA PSB series | 1 file | `solar.sh` | Yes |
| **Electronic Load** | Rigol DL3021 | 1 file | `eload.sh` | Yes |
| **I2C** | Aardvark I2C/SPI adapter | 2 files | `i2c_aardvark.sh` | Yes |
| **I2C** | LabJack T7 | 3 files | `i2c_labjack.sh` | Yes |
| **I2C** | FTDI FT232H | 1 file | `i2c_ft232h.sh` | Yes |
| **SPI** | Aardvark I2C/SPI adapter | 4 files | 2 files | Yes |
| **SPI** | LabJack T7 | 3 files | 2 files | Yes |
| **SPI** | FTDI FT232H | 3 files | `spi_ft232h.sh` | Yes |
| **GPIO / ADC / DAC** | LabJack T7 | 8 files | `labjack.sh` | Yes |
| **GPIO / ADC / DAC** | MCC USB-202 | 1 file | `usb202.sh` | — |
| **GPIO / ADC / DAC / I2C / SPI** | LabJack U3 | 2 files | — | — |
| **UART** | USB-serial bridge (an ESP32 peer on the bench) | 1 file | `uart.sh` | Yes |
| **GPIO** | FTDI FT232H | 2 files | `gpio_ft232h.sh` | Yes |
| **GPIO** | Aardvark I2C/SPI adapter | 1 file | 2 files | Yes |
| **Oscilloscope** | Rigol MSO5000 series | 5 files | — | Yes |
| **Oscilloscope** | PicoScope | 1 file | — | Yes |
| **Logic Analyzer** | Rigol MSO5000 (embedded) | — | `logic.sh` | Yes |
| **USB Hub** | Acroname USBHub3+ | 7 files | `acroname.sh` | Yes |
| **USB Hub** | Yepkit YKUSH | — | `ykush.sh` | — |
| **USB Hub** | Yepkit YKUSH3 (USB ports + GPIO) | 1 file | — | — |
| **USB Hub** | Plugable UD-CAM (RTS5411) | 1 file | — | — |
| **Debug Probe** | Segger J-Link | 2 files | `debug.sh`, `jlink_script.sh` | Yes |
| **Energy Analyzer** | Joulescope JS220 | 3 files | — | Yes |
| **Power Profiler** | Nordic PPK2 | 1 file | — | Yes |
| **Watt Meter** | Yoctopuce Watt | 2 files | — | Yes |
| **Thermocouple** | Phidget temperature hub | 3 files | `thermocouple.sh` | Yes |
| **Webcam** | Logitech BRIO / C930e, ELP global-shutter (AR0234) | 1 file | — | Yes |
| **Robotic Arm** | Rotrics Dexarm | 1 file, nightly on MASTER | `arm.sh`, nightly on MASTER | Reference only (no arm tools) |
| **HSM** | Yubico YubiHSM 2 | 1 file | `hsm.sh` | Yes |

The Acroname, YKUSH, and Plugable USB-hub drivers also have hardware-free unit coverage
(`test/unit/box/test_acroname_driver.py`, `test_ykush_driver.py`,
`test_plugable_driver.py`).

## Coverage Gaps

### CLI modules with no gated unit test

Ranked by risk. These are `cli/` modules that no test in the PR gate imports or drives.

| Module | Lines | Why it matters |
|---|---:|---|
| `cli/core/net_storage.py` | 239 | Net definition persistence. |
| `cli/status.py` | 413 | Status/state rendering. Import-tested (`test_import_surface.py`); the rendering itself is uncovered. |
| `cli/update_check.py` | 138 | Background update-check thread. |
| `cli/terminal/**` | ~830 | The interactive REPL. `test_cmd_box_misc.py` covers `lager terminal` launching it and failing cleanly without its dependencies; the REPL itself is untested. |

`cli/core/net_group.py` and `cli/core/ssh_utils.py` have no test of their own. Every
net-command test in `test_cmd_*_surface.py` routes through `NetGroup`. The `lager ssh` and
debug-tunnel tests reach `ssh_utils`.

Every top-level command group registered in `cli/main.py` is now driven by at least one gated
test. The `test_cmd_*_surface.py` files run the real root group against an in-process box,
the `fake_box` fixture in `test/unit/cli/conftest.py`. They assert the exact request each
subcommand sends. `test_defaults_command.py` covers `lager defaults` against a real `.lager`.
`test/unit/box/test_box_config_pip_udev_volume.py` covers the `box-config` groups that had none.

#### Defects pinned by the command-surface tests

| Where | Defect | How it is pinned |
|---|---|---|
| `cli/commands/utility/defaults.py` | `lager defaults add --watt-meter-net` writes `net_watt_meter`, but `lager watt` reads `get_default_net(ctx, 'watt')`, i.e. `net_watt`. The default is saved, listed, and never used. | `xfail(strict=True)` in `test_defaults_command.py` |
| `cli/commands/utility/defaults.py` | `lager i2c`, `lager spi`, `lager energy` and `lager watt` read a default net that no `defaults add` option can set; only hand-editing `.lager` does. | a two-sided set in `test_defaults_command.py` that can only shrink |

### Defects found by writing the Phase-F tests

Writing coverage for previously-untested modules surfaced five defects. The test-only change
that found them fixes none of them. A test pins each one, so it cannot regress further, and
nobody can "fix" it without the test noticing.

| Where | Defect | How it is pinned |
|---|---|---|
| `cli/core/param_types.py` `CanFrameType.convert` | Tests `'#' in value` **before** `'##' in value`, so a CAN-FD frame always takes the CAN-2.0 branch and dies with `ValueError: too many values to unpack`. The `'##'` branch is unreachable. | `xfail(strict=True)` + a test pinning the exact failure mode |
| `cli/core/param_types.py` `parse_canfd` | Passes `flags=` to the `CanFrame` namedtuple, which has no `flags` field -> `TypeError`, even called directly. So CAN-FD is broken twice over. | same |
| `cli/core/param_types.py` `ADCChannelType.convert` | `'-1'` contains `'-'`, so it takes the range branch and raises a raw `ValueError` from `int('')`. The `value < 0` guard below it is **unreachable dead code**. | test asserts the actual `ValueError`, not the intended `BadParameter` |
| `cli/core/matchers.py` `EndsWithMatcher.feed` | When a chunk ends on `\n`, `split()` leaves a trailing `b''` that is still emitted with its own newline -- so every chunk landing on a line boundary appends a blank line to the user's output. | test pins the exact write sequence |
| `cli/core/matchers.py` `iter_streams` | Line 87 is `elif V1ParseStates.Content:` -- missing `parse_state ==`, so it evaluates an always-truthy enum member. Correct today only because the branches above it are exhaustive; a sixth state would route here silently. | test asserts the source line, and fails once it is fixed |

The three `param_types` defects are all in **export-only** code. `cli/core/__init__.py`
re-exports the CAN types and `ADCChannelType`, but no command uses them, and `cli/main.py`
registers no `canbus` group. They are latent, not user-facing. The two
`matchers` defects are on the live `lager python` output path; the blank-line one is cosmetic and
the `iter_streams` one is currently benign.

Five other param types (`EnvVarType`, `PortForwardType`, `MemoryAddressType`, `HexArrayType`,
`BinfileType`) *are* on live paths -- `lager devenv`, `lager python --env/--port`, `lager debug`
-- and are now covered.

### Undertested -- a test exists, but thin relative to risk

| Module | Lines | Gated coverage | Gap |
|---|---:|---|---|
| `cli/commands/utility/update.py` | 2440 | 14 tests | Only version-ref resolution and the probe. Rollback, staging, service restart untested. |
| `cli/gateway_auth.py` | 521 | 51 tests | Refresh path, the pinned-token path (`LAGER_GATEWAY_TOKEN`) and `test/unit/cli/test_gateway_auth.py`. `gateway_response_hook` remains thin. |
| `cli/config.py` | 435 | 63 tests | Cache, the configparser round-trip and legacy-key migration, `read_lager_json`/`write_lager_json`, `expand_devenv_path` and `get_debug_script_for_net` are covered. `get_includes_from_config` and `_find_config_files` are not. |
| `cli/commands/utility/install.py` | 575 | indirect | Only `install_wheel` is exercised. |
| `cli/commands/utility/uninstall.py` | 1237 | 55 tests | Flag combinations and the privileged-step list for each (default keeps `/etc/lager`, `--purge-config`, `--include-control-plane`, the `--keep-config` alias, `--all` not implying a purge); the purge, backup and key-revocation shell commands run on a temp tree; the `--dry-run` plan text; the lock lifecycle. The real `ssh -t` sudo session and the `--all` extras other than the key are untested. |
| `cli/commands/measurement/{adc,dac,gpi,gpo,thermocouple,watt,energy}.py` | — | 1 each | Same `:9000` smoke pattern. `scope.py` and `logic.py` now have per-subcommand payload tests (`test_cmd_scope_logic_surface.py`), and `communication/*.py` does too (`test_cmd_comm_surface.py`, `test_cmd_bus_surface.py`). |

### Hardware suite gaps

| Gap | Details |
|-----|---------|
| **Logic Analyzer** | No Python API test. 21 CLI subcommands, bash and MCP coverage only. |
| **Exec** | `lager exec` runs the local devenv image, so only `devenv.sh` drives it; no box is involved. `lager ssh` and a command in the box's container are covered nightly by `box_ops.sh`. |
| **Watt / Energy** | No bash integration tests. |
| **Scope** | No bash integration test. 39 CLI subcommands. |
| **BLE** | `radios.sh` (nightly) covers scan, its filters and its limits. `connect`, `info` and `disconnect` never run on hardware: no advertiser on the bench is ours to connect to. |
| **Wi-Fi** | `lager wifi status` and `access-points` cannot see the box's Wi-Fi from a container on the default network: status exits 0 with `Interface detection failed`, and the scan needs `nmcli`, which the image lacks. Only the CLI-side refusals run (`radios.sh`). `connect` and `delete-connection` never run on a bench whose uplink is Wi-Fi. |
| **Rotation / Actuate** | Python API only. The actuate role drives a Dexarm through `move_to_blocking`, with no bounds check and no firmware gate, and has never run on hardware. |
| **Robotic Arm** | Both suites run nightly on MASTER's arm (`arm1`, firmware V2.4.4, PEN module). Not on hardware: `disable-motor` (not run unattended: the arm drops; one budgeted skip), `NotHomedError` (V2.4.x syncs its position at boot), `UnsupportedFirmwareError` (the arm is V2.4.4), and every accessory method -- soft gripper, air picker, laser, conveyor belt, sliding rail, `set_module_type` -- which needs that module attached. Their exact G-code is unit-tested. |
| **Webcam** | No bash integration test. |

## Coverage Strengths

- **Box-side logic**: 74 files / 1554 tests. They cover the box HTTP handlers, debug and J-Link
  paths, locking, net persistence, and device drivers. All are hardware-free and gated on every PR.
- **Communication protocols**: I2C and SPI have 18+ Python API files across three hardware
  backends (Aardvark, LabJack, FT232H) with full 3-suite coverage.
- **Power management**: Supply, Battery, Solar, and ELoad all have full 3-suite coverage, with
  tolerance checks, boundary tests, and safety teardown. Device-specific suites cover the
  Rigol DP821 and the Keithley 2281S.
- **I/O domain**: 17 Python API tests covering ADC, DAC, GPIO, and PWM with real value assertions.
  `test_LabJack_T7.py` is an 11-group suite with env-var configuration, preflight, DAC boundary
  enforcement, stability analysis, and optional loopback.
- **MCP server**: 166 gated unit tests across 11 files, plus an integration suite requiring
  hardware.
- **Regression discipline**: a large share of the box and CLI unit tests are named for the defect
  they pin (`test_uart_bridge_reconnect.py`, `test_dispatcher_channel_resolution.py`,
  `test_gdbserver_zombie_status.py`, `test_jlink_error_masking.py`). Each one documents the
  failure in its module docstring.

## Test File Inventory

```
test/
├── api/                  # Python API tests (87 files, run on box via `lager python`)
│   ├── communication/    # 31 files: I2C, SPI, UART, BLE, BluFi, WiFi, debug
│   ├── io/               # 18 files: ADC, DAC, GPIO, PWM, pin conflict, USB-202, U3
│   ├── peripherals/      #  9 files: scope, arm, webcam, rotation, actuate
│   ├── power/            #  5 files: supply (2), battery, solar, eload
│   ├── sensors/          #  9 files: thermocouple, watt, energy, joulescope, PPK2
│   ├── security/         #  1 file: HSM
│   ├── usb/              #  8 files: USB hub enable/disable/toggle/stress, Acroname
│   └── utility/          #  4 files: binaries, net listing, box info, nets lifecycle
├── integration/          # Bash integration tests (42 files, run from host via harness.sh)
│   ├── communication/    # 16 files: I2C, SPI, UART, WiFi, debug, J-Link, radios
│   ├── infrastructure/   #  8 files: boxes, nets, deployment, devenv, python, generic, box config, box ops
│   ├── power/            #  6 files: supply, battery, solar, eload, keysight, multichannel
│   ├── io/               #  5 files: LabJack, USB-202, GPIO (Aardvark, FT232H)
│   ├── usb/              #  3 files: USB, Ykush, Acroname
│   ├── measurement/      #  1 file: logic analyzer
│   ├── sensors/          #  1 file: thermocouple
│   ├── security/         #  1 file: HSM
│   └── peripherals/      #  1 file: robotic arm
├── mcp/                  # MCP server tests (pytest)
│   ├── unit/             # 11 files: mocked, no hardware -- GATED
│   └── integration/      #  1 file: no hardware needed -- RUN by `mcp-extra`
├── unit/                 # Local unit tests -- ALL GATED (file counts: the headings below)
│   ├── box/              # box-side Python unit tests
│   ├── cli/              # CLI Python unit tests
│   ├── measurement/      # Joulescope / PPK2 / watt unit tests
│   ├── blufi/            # BluFi protocol unit tests
│   ├── tools/            # tests for the scripts in tools/
│   └── test_*.py         # repo-wide guards, plus the DP821 settle helper
├── manual/               # operator-driven, not automated: 2 bash scripts, 1 Python
│                         # import report, and scope_daemon/ (how to drive the
│                         # daemon by hand)
├── assets/               # Fixture data (note: assets/firmware/ holds only a README)
└── framework/            # Test utilities
    ├── harness.sh        # Bash test framework (sourced by all 42 integration scripts)
    ├── colors.sh         # Bash color utilities
    ├── fixtures.py       # Pytest fixtures with auto-cleanup
    └── test_utils.py     # Python test helpers
```

### Local Unit Tests (`test/unit/` -- 469 files)

#### Box Unit Tests (`test/unit/box/` -- 241 files)

`conftest.py` in this directory imports the real `lager` package once, before any test module is
imported. It also stubs the two third-party modules that are neither guarded nor installed
(`flask_socketio`, `pygdbmi`). Without it the suite depends on alphabetical collection order.

| File | What it tests |
|------|---------------|
| `test_acroname_driver.py` | Acroname USB hub driver: contention (bounded session hold, cross-process lock), latency (discovery cache, scan-free warm opens, cycle timing log), and exit cleanup (a parked handle is closed at interpreter shutdown, including through a real subprocess exit) |
| `test_arm_driver.py` | Rotrics Dexarm driver against a scripted serial port: a move's timeout starts when the move is sent, so a move whose ok has not arrived (V2.4.x acknowledges a move only when it is nearly done) times out; `set_acceleration` sends Marlin's P/T/R letters (the old P/T/T string set travel acceleration to the retract value), keeps the arm's retract when none is given, reads the values back and raises `SettingNotAppliedError` on a mismatch; `get_acceleration`/`read_settings` parse M503 past idle `wait` lines and a settings line containing "ok"; V2.4.4 replies with `wait` lines parse; `get_module_type` drains a stale ok first; every accessory and raw-motion helper writes its exact G-code; the driver never sends M892/M895 and only `save_position` sends M889; `move_to`/`move_relative` refuse an out-of-bounds target before any write, and also refuse firmware older than V2.1.4 (where Rotrics swapped X and Y) or firmware that reports no version, `go_home` returns on M1112's ok and times out without it, a move before homing raises `NotHomedError`, the firmware's M114 reply parses (including an `ok` that arrives before the position line), a silent arm fails a position read within three bounded attempts, an `add-all` arm net opens the arm by the serial in its address, and an actuate net's `actuate()` moves through the same checked `move_to` (an out-of-bounds position or old firmware sends nothing) |
| `test_arm_hs_adapter.py` | Robot-arm hardware_service adapter: a serial error drops the cached port so the next command reopens it (hardware_service's own retry does not recognize pyserial errors), `position` retries once but motion never does, and a move wait past 25 s is refused before the port opens because it would outlive the service's 30 s call deadline; the acceleration read retries like `position` while the write does not, and an omitted retract reaches the driver as None |
| `test_audio_analysis.py` | The audio net's level maths on synthesized signals: a full-scale sine reading -3 dBFS RMS, silence and an empty clip reading the floor, a tone's energy landing in its own band and not another, a quiet motor tone standing out of louder broadband noise in its band while the overall level barely moves, the dominant frequency (inside a band, not for silence, short clips or a DC offset), and a malformed band refused. No hardware |
| `test_audio_capture_service.py` | The audio net's `arecord` capture and service with `arecord` faked: the argv (mono, 48 kHz, S16_LE, `plughw:`), fractional durations rounded up and trimmed, windowing, a stream closed early killing `arecord`, busy, gone, permission and unsupported-format failures explained (and a missing `arecord` pointing at `lager update`), the WAV written, level/detect/wait results with a baseline and margin or an absolute threshold, a missing threshold or a bad duration or band refused, the onset time measured on the audio clock, the wrapper's plain return values and output-folder default, and `Net.get` returning the wrapper (and refusing on a Mac box). No hardware |
| `test_audio_id.py` | Sound-card identity (`audio_id`) against a fake sysfs tree: a USB card found with its vendor, product, serial and port, onboard cards skipped, a net finding its card again by serial or USB port after the card number moved, two identical cameras told apart, and a missing card refused instead of falling back to a stale one |
| `test_authorized_keys_sync.py` | `start_box.sh` authorized_keys marker-block rebuild (revocation, no duplicates, foreign keys preserved), its single-instance lock, and the key-sync poller's pid file, marker and own session |
| `test_battery_model_authoring.py` | Battery model authoring (create/export of 2281S memory slots), against hardware-verified ground truth |
| `test_bench_quiesce.py` | The quiesce registry that makes a starting job wait for the previous one's teardown, and the arithmetic tying its bounds to the reap they must cover |
| `test_battery_command_esr.py` | `/battery/command` `set_esr`: offset written, instrument's answer reported, zero is a set, driver refusal |
| `test_battery_model_catalog.py` | Read-only battery model catalog; the 2281S has no `:BATT:MODel:CATalog?` query |
| `test_battery_setpoint_finite.py` | Keithley battery setters refuse NaN, infinity and non-numeric setpoints before any instrument write, and the command they send carries the parsed number rather than the raw input |
| `test_binaries_store.py` | `lager.binaries.store` plus the `:9000` `/binaries/*` and `/download-file` handlers |
| `test_host_ble.py` | BLE and BluFi on a Box whose Bluetooth is on a macOS host: a device addressed by its macOS UUID and a `XX:XX:XX:XX:XX:XX` address refused with the reason (anything else refused too), the Mac's reasons for a failure (permission, Bluetooth off, pairing) and a Linux Box keeping its own address check and BlueZ advice; the handlers' request bodies answered through `handle_command`; the `/ble/command` and `/blufi/command` routes forwarding to the agent only under `LAGER_HOSTLINK=1`; the container's forwarder (the agent's answer and status passed back, an unreachable or silent agent as 502); the agent's routes (behind the link token, the handlers' own actions, the Mac's checks); the installer's Bluetooth packages pinned as the Box image pins them. No adapter or bleak call is involved |
| `test_ble_central_loop.py` | The box BLE `Central()` makes its own event loop when none is passed: no `DeprecationWarning` with no current loop, a working loop off the main thread, and a passed-in `loop` is used; `Central.connect()`/`pair()` return the `Client`, and `start_notify(max_messages=N)` completes on the Nth notification and ignores later ones |
| `test_ble_session.py` | Held BLE GATT session actions on `POST /ble/command`: session open/pair/read/write/notify/close, single-session and adapter-ownership rules (one-shot BLE and BluFi refuse while open), idempotent and forced close, lifetime and idle reaping, per-characteristic sequence numbers, draining buffered notifications after peer disconnect or expiry, and connecting via BlueZ's device record; Bleak is faked |
| `test_ble_sniffer.py` | The `ble-sniffer` role: the `BleSnifferBase` template (lock, `.part` file, stop, a device lost with and without records, the driver's missing-device message) through a minimal stub driver; background capture jobs (start returning once recording begins, progress, stop, busy/missing/silent sniffers failing the start, a device lost after the start, trimming); and the nRF Sniffer serial-protocol driver against a fake firmware with a fake clock, using frames from a real capture: option types, ranges and conflicts checked before the device is touched (the HTTP limit of 300 s and the script limit of a day), SLIP framing, escapes and overlong frames, protocol-1 requests and protocol-1/2/3 frame parsing, pcap records matching the Nordic tool's layout (S1 byte removed, coded-PHY CI kept), record times from the firmware clock and its wrap, protocol-2 advertising told by access address, the request sequence (go idle, version, hop sequence, scan flags, temporary key, go idle), follow with a given or advertised address type, follow-by-name once a good-CRC name is seen, `follow_seen`, data PDUs kept by the RSSI cut-off, `request_stop` ending a capture, an unplug mid-capture keeping the recorded packets and releasing the port and lock, an unresponsive sniffer leaving an existing file untouched, an unknown protocol version, a port that cannot be opened or is held by another program, a missing dongle, the per-device `flock` refusing a second capture, status without opening the port, the data tty taken from the highest USB interface (firmware 5.x has two), pcap record counting, delete limited to `.pcap` files under the output root, pruning captures older than a day, `Net.get` routing and the catalog entry, and `/net/command` start/job/stop/status/delete replies with wrong types as 400 and busy as 409. Also the scan and the RSSI measurement that share it: AD structure walking and decoding (flags, TX power, appearance, 16-, 32- and 128-bit service UUIDs, service data, manufacturer data, padding and cut structures), the device table (per-device and per-channel RSSI statistics, ordering, the longer name kept, one address kept however it is written, the advertisement merged with the scan response, connectable and scannable from the PDU types), the options (address, and the channels that make the hop sequence), the hop request with one, two or three channels, the template with and without a driver that scans, the jobs with no file, the driver's shorter request sequence (scan responses only, no key, no follow) counting good-CRC advertising by sender against the fake firmware and a real frame, stop, unplug and busy, and the `/net/command` `scan` and `rssi` actions with their default durations and job, status and stop messages |
| `test_ble_timeout_bounds.py` | BLE `info` and BluFi `scan` refuse a `timeout` of 0, negative, NaN, infinite or over 300 s before the bleak loop is touched (the BluFi route answers 400), and still run with a valid or default timeout; Bleak is faked |
| `test_box_config.py` | box_config v1 schema validation rules and idempotency hash |
| `test_box_config_addverb_idempotency.py` | mount-add/apt-add/udev-add upsert behavior for provisioning re-runs |
| `test_box_config_cli.py` | `lager box-config` CLI: mount prep, readiness polling, rollback on bounce failure. Also the `network-mode` verbs and `apply`'s host-networking path: the pre-flight refusing before anything mutates, exit codes 0/3/1, the SSH fallback that keeps a stranded box recoverable, `--skip-restart` refusing a pending switch to host, and only `apply`'s bounce confirming that switch to the box |
| `test_box_config_pip_udev_volume.py` | `lager box-config` pip/udev/volume/restart: the JSON each sends to the box-side shim, a PyPI miss stopping `pip add` before the box, a network error not stopping it, direct references skipping the lookup, VID:PID normalization and refusal of a malformed id before the box, `volume remove` and `restart` not acting without confirmation, and restart's three failure verdicts |
| `test_box_dut_cli.py` | `lager dut` CLI detached-list regression fix |
| `test_box_http_server_capabilities.py` | /status capabilities block advertises netCommand based on route registration |
| `test_box_image_publish.py` | What keeps a published box image cheap to pull. `box-image-publish.yml` keeps its layer cache in the registry, not in GitHub Actions, whose cache is scoped to the tag that wrote it so no release could read the last one's; its tag-resolution script is run for a tag push, a cache-only dispatch and a bad tag. `box.Dockerfile` pins its base image by digest and puts nothing but box source below the first source COPY, with a synthetic Dockerfile proving the scan catches a static step placed there. Dependabot moves the base pin, and only the pin: its config ignores minor and major updates of the `python` image, because no pull-request check built the image, so a new interpreter passed CI and then failed to install the image's pins. `box-image-pr.yml` builds the image on a pull request that changes it, pushes nothing, reads `:buildcache` without writing it, has only `contents: read`, and uses the publisher's context, file, platform and action pins |
| `test_box_image_notices.py` | The license notices the published box image carries. The list of vendor downloads is READ from `box.Dockerfile` (wget and curl URLs, source builds, pip installs from a repository, `cargo install`, rustup, `nrfutil install`, third-party apt repositories, vendor SDKs on PyPI), and each needs a row in `docker/licenses/THIRD_PARTY.md` whose pin still matches; an unpinned one must be recorded as unpinned. Synthetic extra downloads and a bumped pin prove the scan catches them. Also that the copies of `LICENSE` and `NOTICE` are byte-identical to the repository root, that the collector runs after every `pip install` and above the first source COPY, that the manifest makes no redistribution claim, that the LabJack LJM, libphidget22, uldaq and Exodriver rows name their license and a notice the image ships (the LJM installer's `license.txt`, copied in the same RUN as the install; the Phidgets BSD text in `docker/licenses/vendor/`; the uldaq and Exodriver texts, taken from the source tree before the same RUN removes it), that no `image.licenses` label is asserted, and that the image no longer installs nrfutil |
| `test_collect_pip_licenses.py` | `docker/collect_pip_licenses.py`, which the image build runs to gather each Python distribution's notice files, against distributions made up in a temp directory: PEP 639 and legacy layouts, a missing RECORD, a license declared three ways, a field holding tabs or the whole license text. Output is byte-identical from run to run, a removed package leaves nothing behind, an unreadable file never fails the run, and the script imports only the standard library |
| `test_box_metadata_endpoint.py` | `/box-metadata`: reading and writing the box's own description, and degrading to empty on a truncated file |
| `test_box_level_command_handlers.py` | Box-level `POST /ble\|wifi\|blufi/command` handlers driving the box's own radios |
| `test_breakpoint_pause.py` | `lager.pause()` interactive breakpoint: timeout handling and resume signaling |
| `test_cleanup_watchdog.py` | Cleanup grace as an *idle* budget: a teardown making progress keeps its deadline pushed out, a wedged one is still cut off, and blocking on an instrument counts as progress. Each child says when it is ready, so that no test depends on how fast an interpreter starts; a child that is slow on purpose keeps a fixed sleep from coming back |
| `test_custom_devices_assign.py` | `lager.devices.assign` and the `/custom-devices/*` handlers behind `lager nets assign` |
| `test_custom_store.py` | Custom-device JSON persistence: USB cable to catalog instrument mapping |
| `test_da1469x_loader.py` | DA1469x ELF symbol reading, loader path resolution, flash/erase/timeout paths. Also the poll helper every loader step waits on: a dropped `mdw` reply is retried to the deadline like any non-matching value, since these reads go through the debug AP while the CPU runs and a marginal SWD link drops one now and then; a link that never answers still fails, naming the read error rather than a value it never read, and a non-RPC error is not swallowed. Plus the bring-up retry underneath that fix: a loader that reads back successfully but never reports ready has its whole preparation re-run up to three times, naming the attempt that failed, while a failed image load, a missing loader symbol or an OpenOCD error still reaches the caller on the first attempt, and a spent budget names the attempt count. Plus the system clock after the reset halt: CLK_CTRL caught on PLL96M is switched back to XTAL32M and confirmed before the loader is loaded, XTAL32M and RC32M are left alone, and a switch that never confirms raises naming the step. And the halt after the `mynewt_main` breakpoint: a core still running logs a warning with the FPB state and the flash carries on, while a halt anywhere else is retried as a failed bring-up |
| `test_da1469x_predicate.py` | `lager.debug.probes.is_da1469x` is the one DA1469x-family predicate on the box. An AST scan of `box/lager` fails on an inline `'DA1469' in ...` test anywhere except that function, the standalone copy in `debug/jlink.py` (which must agree with it), and the CPU-architecture table in `gdb.get_arch`. `flash_device`, the GDB reset and `JLink._is_da1469` must call a predicate rather than spell the test out |
| `test_debug_bin_address.py` | Both debug service clients send a `--bin` load address of 0 as 0, and use `0x08000000` only when no address was given; both send `erase_start` / `erase_size` on `/debug/erase` only when given, with a timeout that grows per MiB |
| `test_debug_connect_ports.py` | `/debug/connect` port overrides are coerced and range-checked at the boundary, because they are used to build the debug backend's command line: a non-integer is refused rather than forwarded. A quoted number still works |
| `test_debug_connect_transport.py` | `transport` on `/debug/connect` reaches whichever backend starts, J-Link or OpenOCD, upper-cased; absent still means SWD. Anything but SWD or JTAG is a 400 before any server is stopped or started. A running server is reused only on the same transport, an entry from before the field counts as SWD, and `/health` lists `connect_transport` |
| `test_debug_defmt_rtt.py` | Defmt RTT decoding wrapper threading and piping logic, plus the down-channel `write()` that makes a decoding session bi-directional — including the late write that must not reopen the telnet port it just released |
| `test_debug_status_target_attached.py` | `/debug/status` must report `gdbserver_running` and `target_attached` separately, keep `connected` pinned to its old server-liveness meaning for older clients, and preserve the tri-state -- None (older box, refused probe, timeout) is not False. Also pins the log-scrape/probe split: the cheap path always runs, the wire read is opt-in |
| `test_debug_erase_verdict.py` | `/debug/erase` must not answer 200 for a J-Link session that never attached, and the verdict predicate `_attach_failed` must stay stricter than the flash-retry predicate `_connect_failed`. Also the request's `erase_start` / `erase_size`: a checked pair reaches `chip_erase` and is reported back as `erase_range`, half a pair or a range outside the DA1469x window is a 400 before anything runs, and `/health` lists the feature. The reported `erase_range` is resolved before Commander runs, so a script cleared mid-erase (a concurrent disconnect) still reports `source: script`; `api.jlink_erase_plan` follows `chip_erase`'s script rules. An nRF5340 app core with no range reports its 1 MiB app flash, and an erase whose read-back is not 0xFF is a 500 even when J-Link confirmed it and evidence is off |
| `test_debug_flash_dispatch_parity.py` | The HTTP debug service (`/debug/flash`, `/debug/erase`) and the Net API (`DebugNet.flash()`, `.erase()`) must select the same flash backend for the same OpenOCD target: both driven through the real `openocd_flash` dispatch for a DA1469x (flash_loader, identical offsets and output) and an nRF52 (`program` / bank erase), building the RPC the same way and reporting a loader failure in the same words; a requested erase range reaches the loader as the same flash offset and `flash erase_address` on both paths, and an out-of-window range is refused by both. Plus an AST scan of `box/lager`: the generic OpenOCD flash commands and the loader generators are called from `openocd_flash.py` and nowhere else, so a private copy of the dispatch cannot come back Also: the J-Link flash runs the new firmware unless the request says `"run": false` |
| `test_debug_halt_route.py` | `POST /debug/halt` stops an OpenOCD core in place: it sends a bare `halt` over the slot's TCL port and never `reset halt`, which would pulse nRESET. A J-Link net is a 400 that names the backend and points at a halt-first `.JLinkScript`; no running OpenOCD is a 400 and an RPC error a 500. The route runs under the probe lock, and `/health` lists `halt` in `features` |
| `test_debug_service_request_body.py` | The box debug service answers a request body the client got wrong with a 400, never a 500 or a hang: a non-integer or negative `Content-Length`, a body that is not UTF-8, and JSON that is not an object (a probe route then never takes the probe lock). An empty body and invalid JSON stay 400, and an object body reaches its handler |
| `test_debug_net_da1469x.py` | `DebugNet.flash()` / `.erase()` hand every OpenOCD flash and erase to the shared `openocd_flash` dispatch -- with the device, the shared timeouts, and an RPC that knows its device -- for DA1469x and other targets alike; `.bin` without an address is refused first; the J-Link backend and a down daemon behave as before; a deterministic loader failure is not retried by `_self_heal`; `erase(start, length)` forwards the pair to either backend and refuses half a pair before any dispatch |
| `test_debug_net_self_heal.py` | DebugNet self-heal retry and session endpoints |
| `test_debug_net_user_scripts.py` | User-script/slot helpers: OpenOCD/J-Link base64 fields and serial in debug_net.py |
| `test_debug_rtt_reconnect.py` | J-Link RTT reader reconnect-aware socket handling across J-Link restart |
| `test_debug_script_root.py` | `debug/jlink.py` carries its own copy of the debug runtime root because it must stay standalone-importable (three tests load it by path so the suite need not import pyvisa); this pins the copy to `probes.RUNTIME_DIR` and fails if an import that would break the standalone load comes back |
| `test_detect_and_configure_rtt.py` | RTT control-block RAM scan doesn't leave core halted in all-stop mode |
| `test_device_lock.py` | Cross-process advisory fcntl lock preventing USB-TMC pyvisa race |
| `test_diagnose_jlink_parse.py` | Box-side J-Link diagnose parsers, pinned with captured JLinkExe text |
| `test_dmm_siglent_sdm3065x.py` | Siglent SDM3065X DMM driver against a fake SCPI transport: CONFigure/NPLC/temperature command forms per function, ranges and NPLC values outside the programming guide refused before the meter is touched, `9.9E37` overload and open as no value, both `SYST:ERR?` reply forms, a rejected setting reported before `READ?`, the `SYST:ERR?` probe at open with a short timeout turning checking off when unanswered, a device clear after every timeout; plus the `dmm` role routing, every `DRIVERS` registry entry resolving to a complete `DMMBase` subclass with the first match winning, catalog entry, and `/net/command` measure/errors/identify replies |
| `test_dispatcher_channel_resolution.py` | `resolve_channel`: v0.32.0 regression where int()-only parsing broke named adc/dac channels |
| `test_drivers_deps.py` | `lager.drivers.deps`, a driver's Python packages: hashed lock parsing (pip options, unpinned lines, URLs and duplicates refused), a pin equal to a box package dropped and a different one refused, an incomplete lock named, pip run into the staged `.deps` with `--only-binary`, `--require-hashes`, `--no-deps` and the bundle's `wheels/`, a pip failure, timeout or size cap keeping the previous version live, stale or missing packages listed as an error, `reinstall-deps`, the loader putting `.deps` after the box's packages, and real offline pip installing a vendored wheel that a runner child then imports |
| `test_drivers_handler.py` | Custom-driver routes (`/drivers`) and `/net/command` dispatch to a custom driver, through a real runner subprocess: typed params and args, bad args refused before spawning, an unmarked method not callable, a stray print not corrupting the result, a driver exception as 502, a timeout as 504, a wrong-role or missing base net as 400, a live `lager uart` session on the base net as 409, a broken bundle as 503 |
| `test_drivers_manifest.py` | `lager.drivers.manifest`: type names and the reserved built-in names, `lager_api`, param and arg specs (types, ranges, choices, defaults, names the CLI already uses), timeouts, and coercing CLI strings and JSON values to the manifest's types |
| `test_drivers_registry.py` | `lager.drivers.registry` against a real temp directory: install, replace (old files gone), a failed replace keeping the old version, a bundle zipped with its folder, the type matching the URL, zip-slip, absolute paths and symlinks refused, size limits, a broken bundle listed as an error without hiding the others, and remove refused while nets use the driver |
| `test_dp800_protection_limits.py` | A Rigol DP800 reports OVP/OCP maxima at 110% of each channel's rated output, so `lager supply` can restore a factory protection limit above the rating |
| `test_download_file_headers.py` | `GET /download-file` names the attachment after the path it resolved, with the three characters a header value cannot carry reduced -- a filename may legally contain all of them. Spaces and parentheses survive, so the download keeps a name the user recognises |
| `test_eload_solar_setpoint_validation.py` | `/net/command` setpoints for `eload` (`cc`/`cv`/`cr`/`cp`) and `solar` (`irradiance`/`resistance`) nets: a NaN, infinite, list or object `value` answers 400 naming `value` before the instrument is reached, instead of NaN passing the range checks (or a 500 for a list); valid setpoints, reads without a value and the solar range errors are unchanged |
| `test_erase_bounds.py` | The shared erase-range rules behind `--erase-start` / `--erase-size` and `DebugNet.erase(start, length)`: `validate_bounds` (ints only, no negative start, no zero size, inside the 32-bit address space, inside the DA1469x QSPI XIP window), `format_bounds` / `bounds_dict` as the service reports them, the loader's `xip_range_to_flash_offset` translation and refusals, and every erase timeout scaling per MiB (loader poll, OpenOCD `flash erase_address`, J-Link Commander); plus `jlink.resolve_erase_range`'s request > script line > default order, loaded standalone |
| `test_ftdi_dispatch_routing.py` | FTDI nets reach the FTDI drivers through the dispatchers, not only when the drivers are built directly: every FT232H, FT2232H and FT4232H net routes through the I2C, SPI and GPIO dispatchers, `params.interface` and the PID reach the driver, a non-MPSSE channel is refused with the reason, a raw `ftdi://` address is used verbatim, and the shared FTDI name set is pinned to the scanner's `SUPPORTED_USB` table so the dispatchers cannot drift from it again |
| `test_ftdi_driver_addressing.py` | The FTDI GPIO/I2C/SPI drivers addressed by part and channel: existing single-channel FT232H URLs are byte-identical, an FT2232H opens at all (it was advertised but unreachable), I2C/SPI refuse the FT4232H's non-MPSSE C/D while GPIO accepts them, ACBUS pins are refused on a part with no ACBUS, the GPIO state cache keys on interface so two channels of one chip stop clobbering each other, and GPIO outputs hold across processes: no reset on open or close, a channel still marked by its latency timer opens without touching a pin, restore is per channel with the latch written before the direction, nets on one channel share one controller, `input()` reads output pins from the register, and the cache migrates from `/tmp` to `/etc/lager` |
| `test_ftdi_stale_usb.py` | `lager.util.ftdi_usb`: an FTDI part re-plugged under a running process opens again. A failed open compares the FTDI devices in the process's shared libusb context with sysfs, creating no libusb context to do it (a discarded one crashed hardware_service in libusb); when they differ (old address, or none) a fresh context becomes the shared one, the replaced one is kept alive, pyftdi's cache is flushed and the open is retried once, for every error shape the bench produced (`ENODEV`, `No USB device with S/N`, `no langid`); with matching lists, unreadable sysfs or a failed refresh the original error is raised untouched, and a part still gone raises the second failure. The GPIO driver re-runs its latency probe after the refresh and shares only the working controller, `input()` recovers without a restart, and the I2C and SPI drivers recover the same way. Where libusb follows hotplug itself (macOS, a libusb without udev) the shared context is current but pyftdi's cache is not: a cache at the old address, or one that remembers no part, is flushed alone and the open retried; a refresh takes precedence when the context is stale too; a failed flush raises the open's error; an uncached or non-FTDI entry, or another pid, is not stale; the check creates no libusb context |
| `test_ftdi_power_up.py` | `lager.io.gpio.power_up.ftdi`, the power-up backend for FTDI gpio nets, whose part stores nothing: a check reads the box's record (nothing recorded reads as `none`, a match is in sync, a recorded pin no net declares is drift, a power-cycled channel is reported not held, a part not on USB is an error, two channels of one part kept apart); an apply drives then records each declared level, writes nothing when in sync, removes this part's stale entries only, and leaves the record untouched when a drive fails; an ACBUS pin, a non-FTDI driver and two levels on one pin are refused; the record reader skips other channels, ACBUS pins and bad entries. Drivers are real `FT232HGPIO` objects with the USB probe and `output` replaced; no pyftdi, no hardware |
| `test_power_up_watch.py` | `lager.power_up_watch`, hardware_service's thread that drives declared FTDI power-up levels once a part is back on USB: kernel uevents parsed (udev rebroadcasts and garbage ignored; only an FTDI USB device being added or bound counts); a poll source reconciles at startup and on a new bus address but not on a removal; an FTDI uevent reconciles before the poll would and other uevents do not; a failed part is retried with backoff and retries stop after success or the last delay; a reconcile that raises does not stop the watch; `LAGER_POWER_UP_WATCH=0` disables it and it starts once; only declared FTDI nets are reconciled, under their device lock, and a busy device is reported; `reconcile_part` leaves a held channel alone, drives and releases a power-cycled one, reports an absent part and an open failure, opens a shared channel once and refreshes the bus view first. End to end, the real watch, reconcile and GPIO driver against a modelled chip: a power-cycled part comes back at its declared levels (not its last HIGH) with no lager command run, and a restart with the part powered moves no pin. No pyftdi, no hardware, no netlink |
| `test_ftdi_url.py` | `lager.util.ftdi_url`: PID to pyftdi product, interface letter/index parsing, and the base-0/base-1 split between OpenOCD's `ftdi channel` and pyftdi's URL — asserted against `probes.parse_device_field` so `@B` cannot come to mean different channels on the two paths |
| `test_firewall_port_allowlist.py` | The deployed `secure_box_firewall.sh` allowlist must match the ports `box/start_box.sh` publishes, parsed from both files rather than duplicated -- including the conditionally-appended `9000` an array-literal read would miss. The two had drifted three times behind a keep-in-sync comment |
| `test_flash_programming_verdict.py` | A J-Link flash that programmed nothing is not reported as done. `flash_device()` returns the failing line as its generator return value, judged on the flash session's own output (a failed or unverified RAMCode download, `Failed to prepare for programming.`, `Error while determining flash info`, a failed attach) and never on `Downloading file`, which J-Link prints first. Also that J-Link's RAMCode for memory access or FPU registers, a signature mid-line, and a verify failure are not verdicts. A DA1469x whose programming failed skips the post-flash reset and says so, while other targets still reconnect the gdbserver. `/debug/flash` reports `programmed` / `error` as a 200 on the J-Link path and `programmed: true` on OpenOCD. A failed flash reports what else was going on: any other J-Link process on the probe (read from `/proc`, taken before the post-flash steps start a client of their own) and, on a DA1469x, whether and how the target reset during programming (`RESET_STAT_REG`, each cause named); a clean flash runs no diagnosis, and an unreadable register does not mask the failure. A Commander session that cannot use the probe (`Selected interface (SWD) is not supported by the connected probe.`, `Target connection not established yet ...`) fails erase and flash, skips the reset and is diagnosed, and a `Downloading file` with no `Flash download` line before the next one fails the flash, a skipped already-matching bank counting as a download. The probe-driving endpoints (`connect`, `disconnect`, `reset`, `flash`, `erase`, `memrd`, not `rtt`) run whole under their probe's lock, a net that does not resolve still reaches its handler, and a busy probe answers 503 naming the holder. Success needs evidence: a J-Link flash with no `loadfile` at all (silent Commander output, as a probe dropping off USB leaves) or a `JLinkExe exited` line fails, a bare `O.K.` after `Downloading file` counts and an API-trace `O.K.` does not; an erase needs `Erasing done.` or a range confirmation. The other-client scan compares serials as numbers (`50115930` is `000050115930`), counts a client that names no probe, leaves out this process's own JLinkExe, and a sampler keeps clients seen during the flash; the `RESET_STAT_REG` read is retried. The lock key is the probe serial; an OpenOCD net with no serial keys on its address so two such probes stay independent, and a J-Link net with no serial stays on `default`. `LAGER_JLINK_REQUIRE_EVIDENCE=0` (or `require_evidence: false` in the request, which the service forwards) accepts a flash or erase without evidence lines while failure lines still fail |
| `test_gdb_controller_leak.py` | GdbController close on failed attempts to prevent fd leak |
| `test_gdbserver_zombie_status.py` | Defunct/zombie gdbserver detection that a bare `os.kill(pid, 0)` check passes |
| `test_hardware_service_fail_fast.py` | `/invoke` fail-fast locking and hang recovery: per-device and per-address locks answer `device-busy` rather than queueing behind a wedged `open_resource`, a hung driver call expires into `invoke-timeout` plus a supervised restart, and a USB-202 net (sent with a `device_id`, no `address`) whose uldaq inventory lost the unit restarts the service, gated on the unit's USB address, and answers `restarting:` with a retry hint before the exit instead of dropping the connection; a LabJack U3 net (`labjack:<instrument>:<address>`) restarts the same way only for the stale-view error, never for a U3 another process holds, a T7, or a macOS Box |
| `test_hardware_service_retry.py` | Close-then-recreate retry path for concurrent Keithley resource collisions; a driver's not-ready sentence (a PicoScope still opening) returned bare with 503 and `error_type: not-ready`, outside the retry |
| `test_hardware_service_redaction.py` | The `/invoke` log line masks secret keyword arguments (`password`, `pin`, `private_key_pem`, ...) while the driver still receives them |
| `test_hsm_net_command.py` | `/net/command` for `hsm` nets: each action reaches its `hsm_hs` method with the login kwargs, a missing password and unknown algorithm, mechanism or object type answer 400 before the device is reached, the password never appears in a reply, and hardware_service's wrapper text is dropped from errors |
| `test_host_ops.py` | apt_install and sysctl_apply SSH execution branches. The host `ca-certificates` upgrade `lager update` runs, including its command run by `sh` against stub `sudo` and `dpkg-query`. Also `udev_apply`, the box-config sudoers rules and bootstrap command, the v2 marker pin, username validation and the bootstrap texts |
| `test_hub_lock_fail_fast.py` | The same treatment on the USB hub path: bounded waits on the module-level and per-hub locks (`hub-busy`), a per-operation deadline (`hub-op-timeout`), the restart that follows, the state sweep's per-hub sub-budget (clamp + `hub-skipped`), and the open-failure restart that exits on a timer after the reply; `/usb/command` answering "restarting" (503) before that exit instead of dropping the connection, and keeping the Acroname `DeviceNotFoundError`'s `reason_code`/`reason_detail` on it. Through the real `self_restart` with only sysfs, the stamp directory, the timer and `os._exit` faked: the response is complete before the deferred exit runs, and the cooldown stamp, the sysfs gate (absent or unknown) and a driver holding no USB context each answer 404 and never exit; the hang path still gates on its timer |
| `test_hardware_service_network_reconnect.py` | `/invoke` recovery for a network-attached instrument whose TCP connection dropped: the dead driver is evicted and reopened within the same call, the instrument works again once it is back instead of failing with "Broken pipe" until the service restarts, and the error while it is gone comes from a fresh attempt. Run against a simulated supply on a loopback socket with a minimal socket driver. Pins the scope: only TCPIP addresses take the path, a USB address never does (libusb's `[Errno 32] Pipe error` included), and the USB stale-session keywords are unchanged. Not covered: a write-only command sent as the first call after a drop is lost without an error |
| `test_host_net_rpc.py` | A script's net object whose driver runs in the macOS host agent: the stand-in wired to the agent's routes through a Flask test client with a fake driver. Methods, properties and attributes all forwarded (a property not read until asked for); bytes, tuples, sets, non-string dict keys and numpy values keeping their types; a driver error raised as its own class, or RuntimeError when the class cannot be imported; private names refused on both sides; a session and a generator staying on the agent as handles; close, and every object released before the next script; a long measurement getting a matching HTTP timeout; `Net.get` returning the stand-in for thermocouple, watt-meter, energy-analyzer, hsm, rotation, actuate and arm nets only under LAGER_HOSTLINK; and the module-level helpers: a dispatcher keeps its own `_make_driver` without the variable, under it the agent runs that dispatcher class's `_make_driver`, only a Box dispatcher class can be named, and all eleven Box dispatchers use the base constructor where the hand-off is installed |
| `test_host_orphans.py` | The macOS host agent's children do not outlive it: a child exits when its parent changes (asks itself to stop, then leaves regardless), and a starting supervisor ends agent children whose parent is launchd -- only this user's, only an interpreter running `-m lager.host worker`/`debug` or the oscilloscope daemon's exact path (including a path with spaces), never a supervised child or itself; asked first, killed only if it ignores the request; a failed process listing is not fatal |
| `test_host_darwin_scan.py` | USB discovery for a container whose USB is on a macOS host: the Mac's USB bus written out as a sysfs-shaped tree (a Linux-style name from the location ID, attributes as files, a device inside its parent hub, one controller per bus, a departed device removed, a serial port as a tty entry inside its USB interface), the Box's own scanner run against that tree as a private copy (Linux-identical addresses, a serial-less device addressed by port, the Box's module left reading the real sysfs), the agent's two routes (bus IDs with unknown kept apart from empty, the instrument list, a failed scan), the container's stand-ins (IDs back in the sysfs reader's shape, anything malformed as unknown, a failed scan raised with the agent's reason), and the `LAGER_HOSTLINK` switches in `self_restart.py` and `usb_scanner.py` staying off unless set to `1`. Device entries are constructed to match one real bench; no hardware or `ioreg` is involved |
| `test_host_darwin_usb.py` | USB enumeration on macOS for the hardware service's self-restart gate, read from the I/O Registry in place of Linux sysfs: devices nested under hubs, two units of one model, a device with no serial, either serial key, an empty plane, and every `ioreg` failure reported as unknown rather than empty. Pins that the function the agent swaps in is the one the gate consults, and that a restart becomes due only when the device is present. Also the device list in the shape `usb_sysfs` returns, which the hub drivers use to confirm a power cycle: keys and formats, a name that follows the port across re-enumeration, the vid/pid/serial filters, an unreadable bus as empty, and the reader replaced where the drivers look. The registry data is constructed; the sysfs-shaped part matches what a real Acroname hub and J-Link reported |
| `test_host_debug.py` | The debug probe and oscilloscope on the host, for a container that cannot reach hardware (macOS): the container's plain TCP forward over real loopback sockets (bytes unchanged both ways, half-close, an unreachable host service), the debug-net stand-in (calls and firmware bytes sent to the relay, errors re-raised, RTT read and written over the bridged port), the agent route that runs the real debug net (method allow-list, bytes as base64, flash from sent bytes, the RTT bridge bound to loopback and closing the session when the client leaves or never arrives), the macOS adjustments to the debug service (`/proc` answered from `ps`, the `-NoGui` Commander wrapper, ARM GDB in place of `gdb-multiarch`, the unanswered GDB query turned off before connecting, a cached GDB whose server is gone replaced), the supervisor's children (restart, stop, kill of one that ignores the request), and the `LAGER_HOSTLINK` switch in `debug_net.py` staying off unless set to `1`. The same hand-off for USB hub ports: the stand-in controller (operations sent with the net, port keys restored, a driver error re-raised as the same class with its classification), the agent route (allow-list, power-on recorded as the dispatcher does), and the switch in the hub dispatcher staying off unless set to `1`. No probe, hub, GDB or J-Link software is involved The host's debug service refuses every request without the link token (wrong token, no endpoint record) and the container's 8765 forward adds it to each request intact, the 8085 forward unchanged; `flash` needs the firmware's bytes, not a path, takes no argument but `flash_address`, and names its temp file with a supported suffix (an unsupported type refused before a file is written); `*_path` keys are dropped from the net record; `connect` takes script content only (a container path is sent as its content, a host path refused); `lager.host init` leaves the token's directory 0700 |
| `test_host_invoke_guard.py` | What the macOS host agent lets `/invoke` reach, since it runs as the Mac's user: every `*_hs` adapter and the drivers nets map to are admitted; a dotted module path (`host.darwin_debug`, `debug.jlink`), a top-level module that is not an adapter, a private or dunder function, and a name a factory-less module only imported (`subprocess.run`) are refused; and the agent's real application has the guard in front of `/invoke` |
| `test_host_bus.py` | SPI and I2C nets in a script, for a container whose USB is on the host (macOS): the stand-in drivers the dispatchers hand out (each call sent to the hardware service's `spi_hs` / `i2c_hs` adapter, results in the drivers' types, config warnings and word size kept, failures raised as `SPIBackendError` / `I2CBackendError`), the unedited `SPINet` and `I2CNet` working on top of them, the adapters taking the arguments the stand-ins send, and the `LAGER_HOSTLINK` switch in `nets/net.py` staying off unless set to `1`. No hardware service or instrument is involved |
| `test_host_io.py` | GPIO, ADC and DAC nets in a script, for a container whose USB is on the host (macOS): the stand-ins a script gets in place of the drivers (each call sent to the hardware service's adapter for that role with the net, a GPIO wait given longer than its own timeout, values returned in the drivers' types), the adapters having the methods the stand-ins call, and the `LAGER_HOSTLINK` switch in `nets/net.py` staying off unless set to `1`. No hardware service or instrument is involved |
| `test_hostlink_net_info.py` | What a script's GPIO, ADC, DAC, SPI and I2C stand-ins send the hardware service on a Box whose USB is on the host (macOS): the net's own name, instrument and `device_id`, never the saved address, matching what the `lager gpo` / `adc` / `spi` command route sends for the same record; several nets on one shared address (six GPIO pins of one FTDI, two LabJack analog pins, two bus nets) each reaching their own pin through a stand-in hardware service that uses the real device-cache rule and the real adapters; the safety interlock still resolving the net by name |
| `test_host_openocd.py` | OpenOCD probes and where the debug servers listen on a macOS Box: the agent putting Homebrew's OpenOCD and its scripts first in the search lists (once, nothing listed twice, found where Homebrew installed it), the not-found hint naming Homebrew, OpenOCD's `bindto` and JLinkGDBServer's `-LocalhostOnly` following the agent's address (this Mac only for a local Box or no address given, every interface for a Box installed for other machines), which addresses count as loopback, the debug service reading the agent's address at start and falling back to this Mac only, and a Linux Box keeping every value as written in the source and binding every interface. No OpenOCD, J-Link or probe is involved |
| `test_host_rigol_scope.py` | Rigol oscilloscopes on a Box whose USB is on a macOS host: the agent's route that starts a Rigol's scope daemon (behind the link token; only a Rigol USB address and the capture card forms a net can name, anything else refused before a daemon starts; a Mac without the daemon told to run `lager install`; daemons listening on loopback), the container's stand-in end to end through that route and the Box's own `rigol_daemons.ensure` with a stand-in daemon (started once, found again, restarted for a new card, reachable at the agent's host name, a DS1000Z through routing), a scope on the network and every scope on a Linux Box still started in the container, the `LAGER_HOSTLINK` switch staying off unless set to `1`, the agent's errors and malformed answers raised as `RigolDaemonError`, a daemon left by a killed agent ended at the next start, and the daemons' short per-user state folder (the longest socket path under macOS's 104-byte limit, mode 0700, a shared folder or a link refused, the agent passing it). No scope, daemon build or USB is involved |
| `test_host_serial.py` | Serial ports for a container whose USB is on a macOS host: the Mac's ports read from the I/O Registry with their USB device and interface (a two-port chip, a device listed twice, a port outside USB), the Linux names the agent gives them (`ttyUSB`/`ttyACM`, lowest free number, kept while others come and go), the Box's unedited lookups run against the agent's tree (cable list, identity round trip to the right channel, find by USB serial), the agent's routes (allow-list, bus re-read before a lookup, failures), a real RFC 2217 round trip between the container's stand-in and the agent's session over loopback sockets with pySerial's `loop://` as the device (all byte values, line settings, a second open failing as a locked port does on Linux, close releasing the device, an absent port, a departed device read as device-gone, an unconnected session released), which ports go to the host at all, and the `LAGER_HOSTLINK` switches in `serial_id.py` and `uart_bridge.py` plus the startup hook staying off unless set to `1`. No adapter or `ioreg` is involved |
| `test_host_serial_open.py` | Serial ports opened by drivers inside the macOS host agent, through a pseudo-terminal standing in for the Mac device: `serial.Serial("/dev/ttyUSB0")` opening the Mac port behind the Linux name (data both ways, the port keeping its Linux name, the bus read again before each open, a port built unopened by `serial_for_url`, reopen after close, an absent name failing with errno 2 as on Linux, a held port's error naming the Linux port, other paths opened unchanged, a failed bus read falling back to the last table, installed once), a Rigol DP700's `ASRL/dev/ttyUSB0::INSTR` resource opened by the real pyvisa-py, `glob_ports` answering `/dev/tty*` patterns from the name table and nothing else, `port_exists` answering a Linux name from the table and other paths from disk, `serial_id.glob_ports` and `serial_id.port_exists` equal to `sorted(glob.glob())` and `os.path.exists` on Linux, both EA drivers' port search going through it, and the agent's `serial_id` lookups (including a `serial://` address) re-reading the bus first. No adapter or `ioreg` is involved |
| `test_host_serial_instruments.py` | Serial instruments driven by their unedited drivers from the macOS host agent, set up as on a Mac (sysfs-shaped tree from a fixture bus scan, refresh-first `serial_id` lookups, Linux-name `serial.Serial`), against a pseudo-terminal answering as the instrument: a Rigol DP711 by `serial://` address (setpoints, output, readback, the port opened once while the cable stays, an unplugged cable read as a dead connection, an absent cable refused) and by a `/dev/ttyUSB0` or ASRL address saved on a Linux Box, through the real pyvisa-py; an EA PSB USB-TMC address falling back to its serial port and passing the IDN check; a DexArm by a Linux port name and by USB serial among the Mac's ports (firmware version, position). No hardware or `ioreg` is involved |
| `test_host_serial_links.py` | `/dev/serial/by-id` and `by-path` names on a macOS Box: by-id names built as udev 252 builds them, checked against links udev makes for common chips (FTDI FT232R, CP2102, Prolific without a serial, CH340 without a manufacturer string, an Arduino CDC device with no `-port0`, an FT4232H port as `if03`), whitespace runs, disallowed characters, kept UTF-8, a serial with a comma or non-ASCII byte left out, udev's 63-byte cut, lowercase IDs; the Mac's own by-path names and a Linux machine's by-path name refused with the reason; the link table (a two-port chip, a J-Link CDC port, identical serial-less adapters sharing one by-id link, a port with no known device); the agent opening a pseudo-terminal by its by-id and by-path links, an absent link failing as on Linux, `serial_id` answering links (exists, follow, glob, the cable list's links, a link's USB identity), the EA search finding its port by id; the serial route keying a port by its Linux name so a second name for it is busy, refusing a Linux by-path with the reason, and allowing the new lookups; the container's safe answers when the host cannot and its calls when it can; and `serial_id.resolve_link` equal to `os.path.realpath` on Linux. No hardware or `ioreg` is involved |
| `test_host_audio.py` | Audio nets on a Box whose microphone is on a macOS host, with `sounddevice` faked: a Linux Box's USB and usb-port addresses finding the microphone, and an absent, unlisted, ambiguous or non-USB one refused; the `lager instruments` entry; the container's measuring code run end to end against the agent's audio route (level, an early stop in wait_for_sound, the microphone released, all-zero audio reported as a permission or mute problem); and what the route refuses, including a net that is not saved, an over-long recording and too many at once |
| `test_host_webcam.py` | Webcams on a Box whose cameras are on a macOS host: AVFoundation's camera IDs read (a UVC camera's location, vendor and product, the built-in camera's plain ID) and the port path a Linux Box records for the same USB port; a net's camera found by an avfoundation, usb-port or USB VISA address, and an address naming no camera or several, or a saved /dev/videoN, refused with the cameras that are here named; the agent's webcam route (behind the link token, only the service's calls, only for a saved webcam net with a video device, a host name and labels a stream can carry, a failure passed back); what the agent's install changes and a Linux Box's values as written in the source; the generated stream script on Linux and on a Mac; the container's stand-ins and the `LAGER_HOSTLINK` switch in the webcam package, the command route (no container-side lookup, the snapshot fetched from the host) and `Net.get` handing a script's webcam net to the agent. Also `unique_ids` in OpenCV's index order (with the BRIO unplugged its index is the built-in camera), and the Mac stream script loading `darwin_webcam` and running a Cocoa run loop on its main thread with the server beside it. `darwin_camera` against a stand-in CoreMediaIO: the BRIO's controls read under the V4L2 names (inactive under auto, white balance and range-less controls left out, power line frequency as a menu), seen through `controls.py` (describe, apply with switches first, lock and read back, clamping), gain's auto following the exposure switch, AVFoundation modes largest first with full resolution keeping the aspect, a camera that is not there, a Linux device still sent to v4l2-ctl, the agent's `HelperBackend` asking a fresh helper per read and write (menus back to ints, retried when empty just after a replug, a refused write not retried, a failure logged), and `install` registering it. No camera, OpenCV or AVFoundation is involved |
| `test_hostlink.py` | The link between a Box container and a native host agent, used where the container cannot reach hardware (macOS): protocol version negotiation, the bearer token (fails closed, constant-time), the shared endpoint record (atomic write, no silent overwrite, no token rotation on re-provision), the agent's guard in front of the hardware service (every route needs the token and a supported protocol), and the in-container relay over real loopback sockets (verbatim pass-through of driver errors, one structured error when the agent is down, recovery after the agent restarts on a new port or token, version mismatch pointing at `lager update`, the status endpoint never exposing the token). No driver or instrument is involved The endpoint record cannot move the agent off loopback, and a relay request target of `@host/x`, `http://host/x` or `//host/x` never reaches another host. A request whose framing the relay cannot trust (a bad or negative `Content-Length`, or any `Transfer-Encoding`) is refused with 400 and ends the connection, so no request embedded after it is forwarded |
| `test_i2c_dispatcher_overrides.py` | Per-call I2C `overrides` apply to one call only: every dispatcher action, `I2CNet` method and hardware_service adapter call puts the cached driver back afterwards, including when the I/O raises; a `pull_ups`-only override keeps the live clock instead of resetting it to 100 kHz; and `config()` still changes the driver for good |
| `test_i2c_hs_byte_count.py` | The I2C hardware_service adapter refuses a negative `num_bytes` on `read` and `write_read` before any driver call, and still passes zero and positive counts through unchanged. The Aardvark driver refuses a negative count itself, so a box script calling `I2CNet.read` or `write_read` with one gets an error and no transaction runs |
| `test_jlink_commander_use_poll.py` | JLinkExe spawned with use_poll=True to avoid fd >= 1024 select() failure |
| `test_jlink_commander_exit.py` | `commander()` when JLinkExe goes away: exiting before its prompt raises `JLinkCommanderExited` naming what it printed last, instead of contextlib's `generator didn't yield`; an EOF from a command mid-session raises instead of being swallowed at the `yield`, which had made a flash whose probe dropped off USB return no output and no error; the EOF `q` causes is still absorbed, and other errors in the body propagate; the message names JLinkExe's last meaningful line, not its USB resync banner |
| `test_jlink_erase_range.py` | The exact Commander sequence `JLink.chip_erase` issues per range source: a DA1469x keeps its bank prelude and never runs a bare `erase`, a request beats the `LAGER_ERASE_RANGE` script line and the 1 MiB default, another part runs `erase <start> <end>` for a request and the full-chip `erase` otherwise, and the `erase` command's timeout scales with the range. An nRF5340 app core erases `0x0-0xFFFFF` by range, never a bare `erase` (the network core keeps it), then reads one word at the start, middle and end, and a word that is not 0xFFFFFFFF, or cannot be read, adds the failure line |
| `test_jlink_error_masking.py` | Three debug-path defects that masked on-bench J-Link failures |
| `test_jlink_memrd_reset_halt.py` | DA1469x reset+halt-before-read gating, regression guard, env-var opt-out |
| `test_jlink_multi.py` | Multi-probe start_jlink_gdbserver with per-probe serial/port/RTT configuration |
| `test_jlink_multi_gdbserver_select.py` | Multi-probe GDB slot dispatch |
| `test_jlink_script_attach_retry.py` | A user `.JLinkScript` defining `InitTarget()` replaces J-Link's built-in, which is what brings the DAP up on a blank or protected part; the attach retries once without the script rather than wedging the net |
| `test_jlink_script_scoping.py` | J-Link scripts are per net: an operation with no net gets none, a net never inherits another's script, and a session's script is cleared when it ends |
| `test_jlink_uncached_verify.py` | DA1469x opt-in uncached QSPI post-program verify to detect false XIP failures |
| `test_probe_lock.py` | One J-Link operation per probe at a time, since J-Link lets a second client interleave with a flash and corrupt its RAMCode download: a second thread or process waits for the first, the wait gives up with `ProbeBusyError` naming the holder, the lock is re-entrant within a thread, a holder that dies releases it, separate probes never block each other, and `holds_probe` holds a generator's lock for its whole life (released on close) while keeping its return value; a thread that waits behind another logs it, naming the holder |
| `test_lager_package_identity.py` | Guards this suite's conftest invariant: `lager` must be the real on-disk package with its `__init__` executed, not a placeholder |
| `test_labjack_batch_read.py` | `POST /labjack/batch_read`: locks on the same device identity `/invoke` does, and writes nothing to the instrument |
| `test_labjack_boot_config.py` | LabJack power-up levels (`lager nets apply-power-up`) against a fake T7 that saves its whole live config and cannot read stored levels back, and a fake U3 whose `configU3` zeroes the omitted fields of a written group: a T7 drives the declared pins before the save, falls back to the BOOTUP register name, refuses while an undeclared pin is an output (driving nothing) unless allowed, and writes no flash on a second run, keyed by serial; a U3 writes every field with only the declared bits changed, clears a declared pin's analog bit, reads stored levels back and errors on a readback mismatch; levels have no default, two nets on one pin must agree, and the hardware_service adapter resolves nets through the GPIO dispatcher and refuses a non-LabJack driver |
| `test_labjack_handle_connection.py` | A T7 opens over USB unless `LAGER_LABJACK_CONNECTION` says otherwise, and a device not found on a named connection fails after two tries, inside the hardware service's 8 s lock deadline; a replugged T7 opens on the next call |
| `test_labjack_ljm_constants.py` | A Mac Box hands LJM its constants file from `LAGER_LJM_CONSTANTS_FILE` and leaves LJM alone without it; the missing-library message names this platform's library file |
| `test_labjack_gpio_wait_for_level.py` | `LabJackGPIO.wait_for_level` against a fake ljm: the timeout runs from the call, so a slow `eStreamStart` counts against it (the old code started the clock after it, and a 0.4 s timeout took 0.7 s); the call never returns before the timeout; the returned elapsed time still runs from the stream start; and the stream is stopped once |
| `test_labjack_model_routing.py` | LabJack model disambiguation across the DAC dispatcher, the LJM batch-read grouping and the device-lock identity: a non-T7 LabJack must reach none of the three T7 paths, and the T7's own routing is byte-for-byte unchanged. Also that the ADC, DAC and GPIO dispatchers refuse a bare `LabJack`, a T4 or a T8 with an error that lists the supported models, and that every listed model routes to a driver |
| `test_labjack_ud.py` | LabJack UD-series (U3) drivers and handle manager against a fake u3 module: pin-name mapping, device selection by serial, and the analog/digital pin mux -- which has no T7 counterpart and fails silently, since a line read in the wrong mode returns a plausible number rather than an error. Also the UD DAC's 0.04-4.95 V range and its absent readback. Also that the scanner omits FIO0-FIO3 from the U3's gpio channels -- they are the U3-HV's fixed high-voltage analog inputs, and while they were advertised a net on them was accepted and then failed at first use. Also the U3 SPI and I2C drivers against a fake `u3.spi()`/`u3.i2c()` written from the LabJackPython source rather than from the drivers: the odd-packet padding SPI must trim and I2C must not, the AckArray bit order (bit 0 is the LAST data byte, so a partially acknowledged write is non-zero and a ported `acks == 0` check would call it success), the unshifted address, the 50/50/52 byte limits, and a transaction that fails when a pin is left in analog mode -- with a negative control that neuters the mux call and asserts the transaction then breaks, so a pass cannot be coincidental. A port open that finds nothing reports a stale USB view only when sysfs lists a U3 on that port and more U3s than Exodriver counts (not for a held, unplugged, or different device, on macOS, or off Linux), and the sysfs port name is validated before it is read |
| `test_load_box_secrets.py` | `load_box_secrets()` returns `{}` on every failure, which makes an unreadable secrets file indistinguishable from a box with none configured -- pins that distinction |
| `test_lock_state.py` | lock_state.py single source of truth for box-side lock behavior; an infinite `ttl_seconds` falls back to the default and a timestamp without a UTC offset is read as UTC instead of failing every lock route; a lock file that is not UTF-8, or whose `ttl_seconds` is not a number or whose timestamps are not strings, reads as no lock on every route |
| `test_logic_net_type.py` | `lager logic`'s workers must resolve nets under `NetType.from_role(LOGIC_ROLE)`; `Net.get` matches on type equality, so a mismatch is a silent no-op rather than an error |
| `test_rigol_mso5000_la.py` | The MSO5000 driver's logic-analyzer surface: the SCPI each method emits, D0 surviving a falsy-channel check, out-of-range channels and bad pods refused, every accepted spelling of the display size, and the uncrossed `LogicDisplaySize`. Walks net.py's Logic branches and the logic mapper to assert every name they call exists on the driver -- the check whose absence let ten undefined methods ship |
| `test_net_get_scope_solar_waveform.py` | `Net.get` gaps: a Rigol MSO5000 analog net's sample cursors, `get_sample_rate()` and `capabilities()` reach the `scope_hs` driver the `lager scope` route uses, not the SCPI driver (#849); `NetType.Solar` returns a wrapper over the `solar_hs` adapter whose reads return numbers and whose out-of-range values are refused before the instrument; `NetType.Waveform` raises `NotImplementedError` naming `NetType.Analog` (#844) |
| `test_net_ready.py` | `wait_for_net`: polling a net through the re-enumerate / hardware-service-restart window, deadline honoured without overshoot, probe selection, and a progress callback that cannot break the wait |
| `test_monitor_state.py` | SupplyNet/KeithleyBattery single-call monitor-state helpers reducing lock contention; the 2281S supply read returning at once in the battery simulator |
| `test_mount_prep.py` | Mount preparation SSH operations via mocked runner |
| `test_net_command_handler.py` | Generic POST /net/command Flask handler dispatch by role and error handling, including a not-ready answer shown without the `Hardware error:` prefix while other device errors keep it; the webcam role's `view`, detailed `status`, `snapshot` options and `record`, with the streamer's refusals and an older stream's answers passed on |
| `test_net_command_numeric_params.py` | `/net/command` numeric parameters for `dac` (`set` value), `gpio` (`wait_for_level` timeout, poll interval, scan rate, scans per read), `arm` (`move`/`move_by` coordinates) and `watt-meter` (`duration`): a NaN, infinite, non-numeric, list or object value, a negative timeout, poll interval or duration, and a scan count below 1 or not whole answer 400 before the device is called; valid values still reach it |
| `test_net_save_uart_identity.py` | `usb_identity_for_net_record`: durable USB identity snapshot at UART net save time |
| `test_mapper_range_checks.py` | Tree-wide guard: no `LO > x > HI` range check in `box/` or `cli/`, a shape that is always false so the `raise` under it is unreachable; plus both ends of the seven inverted bounds fixed in the Rigol MSO5000 and Keithley mappers; a Rigol DP800 supply net refuses a negative voltage or current before sending anything |
| `test_network_mode.py` | Opt-in container network mode: `--network` rendered from box_config rather than hardcoded, the host-mode fallback for an unknown value, port publishing suppressed on host while every `-p` literal stays inside the firewall-allowlist sentinels, the shim set/unset verbs, and the cli/box allowlist agreeing. Also that a switch to host takes effect only through `apply`: every other start keeps the mode the last apply recorded and announces the pending one, a return to lagernet needs no apply, an unreadable snapshot withholds host, and the CLI and renderer agree on the confirmation variable |
| `test_gateway_coresidence.py` | `start_box.sh` beside a gateway that owns lager's host ports, run verbatim against a fake `docker`: a container on lagernet publishing 5000/8080/8765/9000 switches the start to `--no-publish` and writes the marker, an explicit `--publish` is not overridden, and the old `lager` container and exposed-but-unpublished ports are not holders. Any other holder of a published port, ranges expanded on both sides, fails with exit 5 naming the port and the container before the running container is stopped, and `--preflight` stops there. `--publish` clears the `no_publish` marker only after that check passes, so a refused start or a `--preflight` run leaves it in place. A refused `docker run` names the port and its holder (or a process outside Docker), removes the Created leftover and keeps a non-port exit status. Also the order of those steps in `start_box.sh`, and that the deploy script runs the preflight before its teardown, only against a `start_box.sh` that knows the flag |
| `test_container_memory_limit.py` | `start_box.sh`'s container memory cap, run verbatim against a fake `/proc/meminfo`: three quarters of RAM leaving the host at least 1 GiB, no cap on a host too small for both or with an unreadable meminfo, `LAGER_CONTAINER_MEMORY_MB` overriding it (`0` removes it), and `docker run` handed `--memory` and `--memory-swap` together |
| `test_mcp_publish_opt_out.py` | `LAGER_MCP_NO_PUBLISH`: runs the opt-out scan and the port-publishing block of `start_box.sh` under bash with a rendered `BOX_CONFIG_ENV`. A truthy value drops exactly the 8100 mapping, any other value drops nothing, and both opt-outs together drop 8100 and 9000. `--no-publish` still publishes nothing, and host mode warns that the variable has no effect |
| `test_mcp_token_shim.py` | The box-side `mcp-token-*` verbs, with the REAL `_audit` pointed at a temp file: `enable` creates a mode-0600 file whatever the umask and refuses when one exists, `rotate` replaces it atomically and repairs an empty or unreadable one, `disable` is idempotent; no verb touches `box_config.json`, the audit log names the verb and never the value, no verb reads the value back, and the path comes from `lager/constants.py` alone |
| `test_nets_body_validation.py` | `PUT /nets/<name>` and `POST /nets/power-up` answer 400, not 500, to a JSON body that is not an object; `PUT /nets/<name>` refuses a non-string name, role or instrument and writes nothing, so the saved-net cache stays readable |
| `test_nets_display.py` | `lager nets` table no-truncation for long UART pins and VISA addresses |
| `test_nets_power_up_endpoint.py` | `PUT /nets/<name>/power-up` merges a declared level without touching other fields, clears it with null, and refuses non-gpio and non-LabJack nets and levels other than low/high; the whole-record `PUT /nets/<name>` validates the field too; `POST /nets/power-up` makes one hardware_service call per LabJack, locked on the `/invoke` device identity, with only that LabJack's declared nets, lists undeclared LabJack gpio nets, and reports a device error per device |
| `test_net_metadata_endpoint.py` | `/nets/<name>/metadata`: merging purpose/notes/tags without disturbing the rest of the record, and reporting bench.json overrides |
| `test_nets_safety_limits_endpoint.py` | `/nets/safety-limits`: reading and writing a net's voltage/current ceilings |
| `test_nets_state_endpoint.py` | `GET /nets/state`: wedged-instrument resilience, per-instrument probing, LabJack cross-role batch routing through hardware_service (no USB contention), I2C bus scan, and the request deadline handed to the USB batch as a per-hub budget |
| `test_nets_state_stream.py` | `GET /nets/state?stream=1` line format (typed lines, `done` last, deadline cut-offs) checked on arrival over a real socket, client-disconnect cleanup, and the fail-fast paths of both modes: absent-instrument check, per-instrument budget, cooldown, `device-busy` reasons, and the one-call supply batch |
| `test_openocd_dispatch.py` | OpenOCD interface .cfg dispatch and user-cfg override behavior |
| `test_openocd_flash.py` | `openocd_flash`, the one flash/erase dispatch for OpenOCD targets: a DA1469x goes to the RAM-resident flash_loader with absolute XIP addresses translated to flash-relative offsets (out-of-window addresses refused before any I/O), everything else to `program` / bank erase; a requested erase range reaches the loader as a flash offset (named first in the output) or `flash erase_address` elsewhere, and an out-of-window range touches nothing; loader failures name the failed step and a flash dying after its erase warns the board may be blank. Also `OpenOcdRpc(device=...)` refusing `program` / erase for a DA1469x by name before sending anything, and the shared `is_da1469x` predicate |
| `test_prebuilt_image.py` | The pre-built-image block in `box/start_box.sh`: a mutable tag refused before any docker call, the OCI version label asserted and an unlabelled image rejected, `--platform` pinned, the pull sent through a throwaway docker config, and every miss falling back to the local build rather than failing the deploy |
| `test_probes_paths.py` | Per-probe pid/log paths are built from a serial read from a permissive field of a client-supplied VISA address: whatever that field carries, the path stays inside `/tmp`, while an ordinary serial keeps the byte-identical filename it had before so an upgrade cannot orphan a running gdbserver; slot assignment still matches on the raw serial, and the unused `/pip` endpoint stays removed |
| `test_probes_visa_parsing.py` | VISA address parsing for empty-serial FTDI probes |
| `test_process_dir_containment.py` | A detached job's registry directory is named after a request-supplied id: the UUID parse each handler runs is pinned as what actually rejects a bad one, and the containment check beside each join pins where the result is allowed to land, so reordering or dropping a parse cannot silently widen it |
| `test_python_kill.py` | `/python/kill` signals every PID in a job, once per process group, and shares one grace window across the whole set; real forked children, not mocks |
| `test_python_timeout.py` | `--timeout` builds an enforceable deadline: `/usr/bin/timeout --kill-after`, the ceiling applied out loud, and a detached job wrapped only when a deadline was asked for and never capped -- the ceiling tracks the CLI's streaming read timeout, which nothing reads on a detached run; real SIGTERM-ignoring children prove the old argv could not stop them and the new one can; plus a guard that the box ceiling fits inside the CLI's HTTP read timeout |
| `test_python_detach_start.py` | A detached launch answers its client before the work that made it slow -- unpacking, pip, the quiesce gate -- and registers the job on disk first, so a reattach racing the launch opens a file that exists; a job that dies before it ever had a pid reports through its own log as stderr plus an exit marker and reaches a terminal status, never stuck at 'starting' |
| `test_python_service_framing.py` | JSON responses are self-delimiting rather than relying on the socket closing, with the length counted in encoded bytes; streaming responses declare close because they cannot carry a length; and the HTTP/1.0 default both rest on is pinned so raising it cannot silently hang every streamed run |
| `test_detached_job_lock.py` | The box holds a detached run's box lock for exactly that job's lifetime: it heartbeats only the holder the CLI handed over, releases without forcing, and stops rather than fights when the lock stops being that holder's |
| `test_python_service_bad_bodies.py` | python-exec `/binaries/remove`, `/python/kill` and `/python/attach` answer a malformed, non-UTF-8 or non-object JSON body with 400, and `/python/kill` refuses an empty body instead of killing every process |
| `test_python_service_timeout_field.py` | python-exec `POST /python` answers a `timeout` field that is not a non-negative integer with 400 and starts no job, instead of a 500 or a job that `/usr/bin/timeout` kills at once with exit 125 |
| `test_python_service_breakpoint.py` | Breakpoint endpoints on box python/service.py POST routes |
| `test_python_service_multipart.py` | `parse_multipart` after the move off `cgi.FieldStorage`: byte-exact binary fields, repeated names, and the `.py`/`.zip` to BytesIO rule |
| `test_python_service_nets_list.py` | GET /nets/list handler returning saved net array or empty on missing/invalid JSON |
| `test_python_service_nets_put.py` | PUT /nets/<name> on the python service refuses an FTDI gpio net on an ACBUS pin (AC0-AC7) with the driver's message, and still saves AD pins, other roles and other instruments |
| `test_request_body.py` | `json_object_body` on its own: an empty or whitespace-only body is `{}` under any content type, and a body sent without a JSON content type is refused as not JSON even when its text parses |
| `test_render_docker_args.py` | Sourceable bash output preserves docker-run args through array expansion |
| `test_start_box_host_paths.py` | `start_box.sh`'s box_config host-path loop, run verbatim: an existing file or directory is left alone with no warning, a missing path is created |
| `test_render_packages.py` | pip/cargo/npm renderers preserve only their own config fields and soft-fail gracefully |
| `test_rtt_handlers.py` | Bi-directional RTT over the `/rtt` WebSocket namespace: read loop, J-Link banner stripping, shutdown cleanup, and the three ways a held RTT port is freed — a departed client (which the loop's own heartbeat cannot detect), a wedged reader, and the port-keyed guard that keeps two channels of one net independent |
| `test_run_record.py` | The box's run record: RFC 8785 canonical JSON (UTF-16 key order, ECMAScript numbers), instrument serial numbers read from net addresses (instrument vs adapter), the record-store box ID and MAC-derived hardware ID, sanitizing what the client asserts, script assertions, the exit reason for every way a run ends (exited, timeout vs a script's own 124, cancelled, disconnected, start-failed, lost on restart), the sequence counter, and the two recording modes -- local keeps no bytes, collected retains them by hash and refuses a run it cannot record, saying why and how to fix it (ownership vs disk space); every record validates against the published schema |
| `test_run_record_e2e.py` | Run records through a real `/python` service and real child processes: the log hash the CLI computes from the stream equals the box's, a downloaded file checks against its recorded hash (and a changed one is reported), the box's code hashes equal the client's, a `/python/kill` is recorded as cancelled and a dropped client as disconnected, a collected box answers 503 instead of running unrecorded, and the record is gzip-compressed for a client that accepts it and plain for one that does not |
| `test_run_record_schema.py` | The run record's schema, example and specification agree: the schema is valid draft 2020-12, the example validates, and every field and exit reason in the schema is described in `docs/reference/run-record.md` |
| `test_safety_handler_paths.py` | A net's `max_voltage` / `max_current` ceiling holds for the driver calls the box's own routes make, run end to end through the real `/invoke`: `POST /supply/command` `ovp`/`ocp`, `POST /battery/command` `set_voc`, `set_volt_full`, `set_volt_empty` and `set_current_limit`, and an e-load `cc`/`cv` setpoint on `POST /net/command`. A setting over the ceiling is refused and never reaches the instrument; one within it is set; e-load `cr`/`cp` take no ceiling; a net with no limits is unchanged |
| `test_safety_interlock.py` | Per-net voltage and current ceilings enforced on instrument commands |
| `test_script_backend_sniff.py` | `sniff_script_backend` routes a debug-script override by format so `DebugNet.connect(script=...)` works on both backends: extension beats content, every declared extension and marker is asserted individually because a base64 blob has no filename to fall back on, and an ambiguous file abstains rather than picking a side. Also pins the two J-Link forms the marker list misses (`InitTarget(void)`, `JLINK_ExecCommand`) — safe, because abstaining raises rather than guessing, but it is why `jlink_script=` exists |
| `test_secret_file_ownership.py` | The ownership block extracted verbatim from `box/start_box.sh`: mode 0600 grants the OWNER alone, so a secrets file owned by the host login user locks the container runtime out of its own secrets. Also that the shipped default list names the MCP token path the box's `constants.py` names |
| `test_run_record_ownership.py` | The run-record ownership block extracted verbatim from `box/start_box.sh`: a records root something other than the container created (a collector's `sudo mkdir`) is repaired through the granted `etc_lager_perms.sh` helper with no arguments, never a `sudo chown -R`; a healthy root never reaches sudo, and one the helper cannot fix is reported with the command that does |
| `test_serial_id_cables.py` | tty enumeration and resolution via fake /sys tree lookup. `list_cables()` identity fields against a fake `/dev/serial` tree: manufacturer/product (missing, blank and control characters give null or are stripped), interface number, by-id/by-path links (the `-usb-` by-path name beats `-usbv2-`, identical serial-less twins share one by-id link so only one tty reports it, links outside `/dev` are ignored), and a missing `/dev/serial` gives nulls rather than an exception |
| `test_siglent_spd1000.py` | Siglent SPD1000X (SPD1168X) supply driver against a fake SCPI transport: exact command forms and no `*OPC?`, the inter-command pacing, output on/off and CV/CC from the `SYSTem:STATus?` bitfield (a failed read is unknown, not off), `SYSTem:ERRor?` parsing, OVP/OCP and setpoints above the model maximum refused before any write, monitor and text state reports (measured values, never setpoints, with the output off), dispatcher, hardware_service module and net mapper routing, and that the scanner catalogs f4ec:1410 as a one-channel supply |
| `test_solar_ea_set_failure.py` | The EA solar simulator's irradiance and resistance setters raise `SolarBackendError` when the stop/write/restart sequence fails, instead of returning the requested value (or a read-back) as if the set had happened; a successful set still returns the requested value |
| `test_store_path_containment.py` | A binary name, a device-lock key and a DFU staging file are each named after something off the wire: the existing reduction is pinned as what rejects, and the containment check beside each join pins where the result lands, so widening a reduction cannot silently widen the directory. Also pins that names with spaces, `+` and parentheses still work, since the CLI forwards the basename of any local file |
| `test_spi_negative_word_count.py` | A negative SPI word count is refused by the hardware_service adapter (`read`, `transfer`), the dispatcher (`read`, `transfer`) and `SPINet` (`read`, `transfer`) before anything reaches the driver, since `data[:n]` with a negative count drops trailing words and `[fill] * n` is an empty transfer; zero and positive counts still pad and truncate as before |
| `test_spi_word_conversion.py` | SPI word/byte packing shared by every backend: the LSB-first bit reversal, the multi-byte split, the oversize refusal and the short trailing word. Every expected value was captured from the T7 driver before the helpers moved to `SPIBase`, so the suite fails if the move changed any observable output -- the helpers were lifted so a second LabJack family could reuse them rather than carry a copy of the reversal that disagrees only on a scope |
| `test_ssh_runner.py` | SSH key selection and auth fallback logic |
| `test_ssh_setup.py` | `lager ssh-setup` command and SSH key provisioning with TTY passthrough |
| `test_start_script_resolution.py` | Which `start_box.sh` a `lager box-config` bounce runs, executed under `sh` against a fake `~/box`: the flat layout, a never-flattened `~/box/box`, both present (the nested copy wins over an older top-level one), a top-level wrapper, a nested script whose `lager/` tree is missing, and the script always run via `bash` so a copy without the executable bit still starts. Also the build skip: `LAGER_SKIP_BUILD` is set only when a `lager` image exists and the resolved tree hashes to the recorded build hash, with every other case (no image, no record, a changed tree, a record for the stale top-level tree, an empty tree) building |
| `test_start_services_shutdown.py` | How the container's service supervisor stops, run from the functions in the shipped `start-services.sh` against a fake service: a TERM reaches the service, the script exits only after the service has finished shutting down, a stopped service is not restarted, and a crashed one still is. Also that every service starts through `start_service` and the script ends in `wait`, since bash runs a trap only after the foreground command returns |
| `test_state_unknown_is_not_off.py` | A state report says "unknown", never "off", for a read that failed: the strict on/off reply parser; each supply's (DP800, DP700, EA, Keithley 2281S) and the Keithley battery's and DL3021's reporting read against every reply shape, with `output_is_enabled` kept a plain bool; battery readings `None` not 0; YKUSH's pykush error value not read as enabled; `/nets/state` `?` on/off slot, `enabled` present only when known, unread watt/energy readings as `?`; LabJack T7 integer pin 0; two nets on one hub port |
| `test_stream_disconnect.py` | `peer_is_connected` and the idle tick that let the box notice a vanished client in under a second instead of waiting for the script's next write |
| `test_stream_teardown.py` | `lager python` child reaped when the client disconnects mid-run, instead of orphaning at 100% CPU holding a device flock |
| `test_sudoers_contract.py` | The `/etc/sudoers.d/` ownership contract: Lager writes exactly three files there, never globs and never touches the directory itself, and every writer — including the shell copy in `setup_and_deploy_box.sh` — emits the banner telling an operator those files are regenerated wholesale. Also pins the recorded escalation posture: the box login user is root-equivalent by design, and no source may claim a scoped entry confines it. Also the one-session install: no deployment script runs `find` or a recursive `chown` under sudo; the `/etc/lager` helper is granted by exact path and never install-granted; every `systemctl` the deploy runs has a rule; and, RUN under bash, the session script renders and parses, accepts the real box-config text and refuses a rule for anyone else or a marker outside `/etc/lager`, the digest changes with the user, the VPN interface, the rules and the helper but not with a comment, and the check that skips the session has no terminal and only `sudo -n`; with no terminal, a box whose sudo would ask for a password stops the install before the session, and one with passwordless sudo goes ahead (asked with `sudo -n -v`, so a NOPASSWD grant for `true` alone still stops it). The session installs Docker, buildx and the PicoTech SDK (left out with `--skip-picoscope`) before it records its marker, and the skip check wants Docker, buildx and the SDK headers; the buildx binary, run against stubs, is installed root-owned only when it matches its pinned SHA-256, is refused when it does not, and an architecture with no pinned digest is refused rather than given amd64; nothing is fetched as root |
| `test_supply_command_handler.py` | `POST /supply/command` handler, covering v0.32.0 hardware-found regressions |
| `test_supply_net_api.py` | The supply/battery/e-load surface a `Net.get` script reaches: a channel-less `disable_ocp`/`disable_ovp`/`get_monitor_state` acts on the net's own channel (#846); every `EAMapper` call target exists on the EA driver, EA reads parse or give `None` (#843); supply `state()`/`get_full_state()`, battery getters and `print_state()`, DL3021 `print_state()` return their values (#845) |
| `test_trigger_option_contract.py` | `lager scope` and `lager logic` trigger options against the shared handler and the real MSO5000 mappers: every offered value and every default reaches a method the mapper defines, the scope/logic spellings that differ (`read_write`, `ack_miss`, `rising`, `gt`) map to the same condition, hex `--data`/`--address` arrive as integers, and `lager dac` refuses a voltage above 5 V |
| `test_uart_bridge_params.py` | UARTBridge serial parameters: a `timeout` reaches the opened port (default 0.1 s), parity names and pyserial letters map to pyserial's constants, and any other parity raises before a port opens. The drivers the dispatcher builds for sessions keep the 0.1 s read timeout |
| `test_uart_bridge_reconnect.py` | UARTBridge re-enumeration healing after an adapter changes its /dev/tty node |
| `test_uart_session_cleanup.py` | Websocket UART read loop heals in place instead of stopping on a failed read, plus the three ways a held UART net is freed — a departed client (which the loop's own heartbeat cannot detect, because the loop writes it), a wedged reader, and an operator force-release. Also that a read failing after teardown closed the port is not a read error, and that the in-use error names the net holding the device |
| `test_uart_stream_request_body.py` | `POST /uart/net/stream` answers a body that is malformed JSON or not an object, and an `overrides` value that is not an object, with a 400 instead of a 500. An object body still reaches the stream with its netname and overrides, and a null or missing `overrides` means none |
| `test_usb202_device_release.py` | The MCC USB-202 ADC, DAC and GPIO drivers release the uldaq device after every operation, including when `disconnect()` raises |
| `test_usb202_gpio_cache.py` | `USB202GPIO`'s GPIO state cache file, which sits at a fixed path in /tmp: a key holding a Python expression is not executed when the file is read back, keys that are not tuples are skipped, and a written state still reads back for the same pin and not for another |
| `test_usb_address_enumerated.py` | `self_restart.usb_ids_from_address` and `usb_address_enumerated`, the address matching that gates a box service's self-restart and the /nets/state unplugged verdict: VID, PID and serial read from a VISA USB address in either hex case, a `port-` slot returned as the serial, non-USB and malformed addresses as unknown; an unknown bus, a missing VID/PID, another unit's serial, an unreadable serial and a `port-` slot with and without `port_slots`; `usb_device_enumerated` answering unknown for a non-USB address without reading the bus |
| `test_usb_cycle_reenumeration.py` | `USBNet.cycle`'s re-enumeration verdict, read from the kernel's USB topology rather than from the hub: the bus sampled before the port is cut and again while it is dark, so what left in between is what the port carries. All four outcomes -- a device that returns, one that does not, a genuinely empty port, and a bus that could not be read (which must never be reported as empty) -- plus power restored on every path, a bounded wait, and a guard that the Acroname and YKUSH drivers still inherit this rather than overriding it. Also: Acroname and YKUSH run off/wait/on inside one hub session (a failed re-power names `recover`), and a cycle straight after `enable`/`toggle` waits for the just-powered device instead of reporting the port empty |
| `test_usb_devices_dfu.py` | `GET /usb/devices` sysfs enumeration and `POST /usb/dfu` list/download/detach argument building, and what `POST /usb/command` reports for each `cycle` result: the message and the `outcome` field |
| `test_usb_port_parsing.py` | Which hub port a saved USB net names: `pin` wins over `channel` only when set, so an integer pin of 0 addresses port 0 instead of falling through or dropping the net; the dispatcher and `USBNetWrapper` agree |
| `test_usb_scanner_custom.py` | Custom-device surfacing in box HTTP scanner GET /instruments/list. Also the SuperSpeed companion dedupe: one physical dock lists as one instrument, and a missing bus root pairs nothing rather than pairing everything. Also what the Dexarm handshake -- the one scan step that WRITES to hardware -- is allowed to touch: every channel of a multi-interface chip and every saved uart net's tty reach the exclusion set, a foreign or unresolvable VID:PID is never opened at all, a port held by another process is skipped, an arm that a saved arm net points at is listed with no write at all (a handshake there used to take that arm's reply in the middle of a command), and `LAGER_ARM_PROBE` off/force widen or close the gate without ever dropping the exclusive open or the modem-line settings. The handshake reads past V2.4.x's idle `wait` lines, within the same one-second budget. |
| `test_usb_scanner_jlink.py` | Any SEGGER (VID 0x1366) device is detected as a J-Link debug instrument with the DEVICE_TYPE channel: on-board J-Link OB PIDs 1015 and 1051 get their own names, the J-Link OB variant 1025 and any other unlisted PID fall back to `J-Link` with the real PID in the address, listed models keep their names, and an unknown PID from any other vendor is still skipped |
| `test_usb_scanner_u3.py` | #515: a LabJack U3 reports no USB serial, so `scan_usb` addresses it by topology (`USB0::0x0CD5::0x0003::port-<sysfs>::INSTR`); two serial-less U3s get two addresses, a unique real serial is kept, and a U3 is topology-addressed without joining the multi-tier hub dedupe |
| `test_usb_scanner_uart_fallback.py` | UART enumeration without USB serial by matching sysfs path; two identical adapters keep distinct ttys and the channel catalog stays unmutated |
| `test_webcam_controls.py` | The webcam streamer's `controls.py`: MJPEG modes parsed from `v4l2-ctl --list-formats-ext` (fractional rates kept; a global-shutter camera's 90 fps MJPEG modes sorted by area whatever order it lists them in, its YUYV-only limits never offered), controls parsed with their flags (a hex flag v4l2-ctl cannot name is not `inactive`) and menu items, exposure found under either kernel name, every image control described and set in the camera's own range (brightness -64..64, focus 0..1023), bools written 1/0, a menu value the camera does not list refused, saved controls written switches first and a value its auto switch takes over skipped, a lock turning every auto off and keeping every value, the read-back comparison, pan clamped inside the picture, the crop box following it, and rotation and flips, with OpenCV and numpy giving the same pixels; one-step view requests (`plan_view`: what is clamped is named, anything else is refused, the pan follows a turn, a reported view sent back is unchanged), regions, the coordinate grid's density, a still's options to and from the `/snapshot` query, and `render_still` cutting at the camera's own pixels; a recording's options to and from the `/record` query, its frame size and default rate, frames of another shape fit between black bars, and `record_video` against a stand-in clock and writer (one frame each frame time for the whole duration, whole frames that cover the duration, the camera's frames and its longest stall counted, a frame fit once however often it goes in, the stop at the size limit, a slow encoder stopped when the time is up), and numpy numbers as its options |
| `test_webcam_detection.py` | sysfs-based webcam detection (`_by_camera`) against a fake sysfs tree: any UVC camera detected and only named by the catalog, capture cards, non-UVC, platform and metadata nodes left out, each camera mapped to its own capture node, port addresses for a missing or shared serial, the whole `list_instruments` scan with cameras, and `resolve_video_device` finding a net's camera after renumbering, and `address_for_node` giving a node's camera an address (serial, else port, else none) that finds it again under another number |
| `test_webcam_net_wrapper.py` | The webcam net's `snapshot()` / `frame()` reading the running stream's `/snapshot` (and `?raw=1`) over 127.0.0.1, with errors for a stopped stream and for no frame; `controls()`, `set_control()` saving what the camera took and refusing what it did not, and `lock_controls()` turning every auto off, saving every control for the net, and reporting a value the camera clamped; `snapshot()` options reaching the streamer and `last_frame` describing the answer, `view()` / `set_view()`, numpy numbers, and a stream from before these options named as one to restart; `record()` writing the stream's video to a path or the run's output folder, `last_video`, a missing folder found before the recording, a video with no description refused, and the stream's refusals raised with their reason |
| `test_webcam_stream_state.py` | `WebcamStreamState.add_stream` persisting the `source`/`started_by` origin fields, `get_stream_info` returning them, and the generated streamer script still compiling with the `/snapshot` handler in it. Also the generated server run in-process with a stand-in cv2: the viewer page and its two assets served from `static/webcam/`, every other `/static/` path (traversal included) a 404, `/api/info` with and without a state file, and `/api/streams` read from the state file. Pan and orientation kept in the state file, zoom reset re-centring the pan, the body-less POSTs accepting a body, mode changes (before capture, refused, and the capture thread's switch with both fallbacks), unknown controls refused, and the per-frame rotate-then-crop. A stream start writing no control nobody set (an older record's focus and brightness defaults included), saved controls put back at start switches first, focus and brightness in the camera's range through their endpoints, every named control settable and saved, `/snapshot?raw=1` serving the frame before the view, `camera_model` following a by-id link, and settings kept in their own file across a stop and a rename Also `/api/view` and `/api/view/set` (one checked step, changes at the same time all counting), the stills `/snapshot` makes, and the capture thread against a stand-in camera: a snapshot after a view or mode change shows it, a full-resolution still is shared by the requests that wait, leaves the stream in its own mode and is skipped when its requester gave up, and a capture thread that ended starts again on the next request. Also `/record`: the video's rate and size, the stream mode's rate when none is asked for, the stream's view in the video, 640 pixels unless more is asked for, no start from the frame of a camera that stopped, one recording at a time, the temporary file removed, an earlier streamer's leftover files on the same port removed, and a 400, 503 or 409 that says why. A camera that stops delivering is let go after `READ_FAIL_S` (node released, rate 0, no old frame passed off as new), found again by the next snapshot or by a viewer left open, and followed to another `/dev/videoN` by `find_camera`; the rate reads 0 once frames stop. `start_stream` returning once the stream accepts a connection, and naming the log's last lines when the stream ends as it starts; a Mac camera not opened while macOS denies or has not answered camera access, which `/api/info` reports (None on Linux) |
| `test_webcam_ui.py` | The webcam viewer page (`static/webcam/webcam.js`) under node with a stand-in DOM: `LIVE` / `STALLED` / `WAITING` / `OFFLINE` from `/api/info`, a gateway 401 signing the page out and stopping the feed, no HTML sink in the script, the Net picker moving to another stream's port and refusing any value that is not a port on this host, the zoom and focus POSTs, the snapshot file name, the resolution pickers and a refused mode's note, exposure and gain shown only when the camera has them, gain held while auto exposure is on, focus and brightness sliders in the camera's range and hidden without them, white balance held under auto, a slider for each image control the camera has, the power line frequency options, drag, arrow-key and double-click panning, and the rotate and flip POSTs |
| `test_wifi_scan_parse.py` | The box WiFi scan's parsers on captured `iwlist` and `nmcli -t` text: a dBm level written with a space before the unit and a relative `60/100` level read as percentages (clamped, never the 50 default), an unreadable or zero-scale level falling back to 50, encryption on/off as Secured/Open, a terse BSSID and SSID with escaped `:` and `\\` kept whole, a hidden SSID and a line without four fields, and the table sorted strongest first with long SSIDs cut to 24 characters |
| `test_plugable_driver.py` | Plugable RTS5411 dock driver: USB hub-class per-port power switching over pyusb -- ganged/no-switching hubs refused without touching a port, a disable NOT judged by device presence (the kernel cannot see a disconnect while a port is unpowered, so the sysfs node persists), cycle restoring power on every failure path and reporting re-enumeration, off-time range enforced before any transfer, SuperSpeed companion pairing refused when ambiguous, network-device and inter-hub-link guards, one-session batch reads, handle disposal on every path |
| `test_ykush_driver.py` | YKUSH USB hub driver: device-contention regression from an indefinitely cached handle; a switch the hub acknowledges but does not carry out (a YKUSH3 in GPIO port-control mode) raising, while an unreadable read-back does not |
| `test_ykush3.py` | YKUSH3 (`04d8:f11b`) support: scanner catalog and channels (three `usb` ports and three `gpio` pins; the 5V output deliberately not a net, and the original YKUSH has no GPIO), usb nets on the YKUSH driver. After the hub re-enumerates, pykush's "YKUSH device not found" counts as an open failure, so hardware_service restarts on the hub's address for a GPIO net. GPIO pins 1-3: the hub's read/write commands sent and their acknowledgement checked (no answer, or an answer for another pin, raises), the port-control enable never sent, pins and levels validated before anything is sent, the hub's lock shared, and routing through the GPIO dispatcher, the Python API, a `ykush:` device id and hardware_service's restart address |
| `test_yubihsm2_driver.py` | YubiHSM 2 driver against a fake `yubihsm` namespace: one open, login and close per call (also on error), signing mechanisms, key generation defaults, `yubihsm` errors mapped to messages that never carry the password, reset waiting for the device to return, and the `hsm_hs` base64 adapter. When `yubihsm` is installed, its enum names are checked against the driver's tables |
| `test_automation_exports.py` | Static parse of `automation/__init__.py`'s lazy export table: no name guarded twice, every returned driver reachable under its own name, everything in `__all__` resolvable -- the copy-paste class of defect that made one driver answer to another's name |
| `test_io_imports.py` | The `lager.io.*` import surface and re-export identity; asserts the removed root-level aliases stay removed |
| `test_bench_endpoint.py` | `GET /bench` on the box HTTP server: the body is the bench manifest built from the loaded MCP state (`box_id`, nets with `dut_connection`, `reference_keys`, `metadata_sources`, `capability_bindings`); `ETag` is the quoted content hash and a matching `If-None-Match` in any spelling (quoted, weak, bare, listed, `*`) gets 304 with no body; a build failure is a 500 that says why; the first request on a process that never called `init_state` loads from disk once |
| `test_status_bench_fields.py` | `/status` advertises `capabilities.benchManifest` from the route's registration (never hardcoded), the real app mounts `/bench`, and the nets block carries `dut_connection` and `test_hints` with the same present-when-unset contract as `purpose` |
| `test_lscp_codec.py` | The LSCP/1 frame codec in `measurement/scope/lscp.py`: header and per-channel layout, and counts-to-volts scaling, checked against a fixture the Rust encoder produced, so the daemon and the Python decoder cannot drift apart on the wire |
| `test_picoscope_bench_features.py` | The PicoScope driver's bench-scope settings: acquisition, holdoff and roll tokens, display settings checked before the daemon stores them (persistence, zoom, XY, math, FFT), cursors handed to the daemon so an open page follows, `get_state` naming channels by letter, and the box-side spectrum finding each tone at its frequency and RMS amplitude |
| `test_picoscope_net_mapper.py` | The PicoScope net mapper that `Net.get(name, NetType.Analog)` returns: calls reach the driver with the net's own channel as the default, and a feature a PicoScope lacks raises and names the gap instead of returning zero |
| `test_picoscope_streaming_api.py` | `stream_start`, `stream_frames` and `stream_capture` on the PicoScope driver: the keyword arguments the Python reference documents, and a CSV layout identical to the one `lager scope stream capture` writes |
| `test_picoscope_time_position.py` | The PicoScope horizontal position: a time offset becomes the trigger's pre/post split of the block, clamped at one window of travel each way, and reads back as the offset in force |
| `test_rigol_trigger_level.py` | The exact SCPI the Rigol MSO5000 driver sends for the edge trigger level: one real in the trigger source's units, not the two-argument form the instrument rejects without an error |
| `test_scope_bench_actions.py` | The box handler's status, trigger readback, acquisition, holdoff, roll, display and spectrum actions: refused on a Rigol net before anything reaches the instrument, a missing value named, and each answered with the sentence the CLI prints |
| `test_scope_command_grammar.py` | The web UI's command grammar (`static/scope/commands.js`, run under node) against the real box handler, so a renamed action cannot leave the page sending commands the box rejects |
| `test_scope_cursors.py` | Typed scope cursors: interpolated voltage under each cursor, delta-t and 1/delta-t, a cursor outside the record or on a disabled channel reported as absent, one pair per instrument shared by every net, and the browser's interpolation agreeing with the box's |
| `test_scope_daemon_client.py` | The box's client for the oscilloscope daemon: pushed captures and state never taken for a reply, an error reply that leaves the connection usable, a lost connection reported as unavailable and a silent one as a timeout, a refusal while no unit is open (still opening, none found, lost) raised as `ScopeNotReady` and never as unavailable, and captures subscribed on a connection of their own with one credit returned per capture, each yielded once and in order |
| `test_scope_net_migration.py` | Converting saved scope nets to the `scope` and `scope-channel` roles: every old record becomes a channel with its name and pin, exactly one scope net appears per physical unit, and a second read changes nothing |
| `test_scope_position_controls.py` | The web scope's position fields and their console verbs: the arrow keys and each field's up and down buttons step the last digit shown and keep its places through a carry, and a bare 0 steps a tenth of a division; a held button repeats, and a press is one step; the buttons are on all three fields and off on an unwired channel; the horizontal field applies a typed value only on Enter or blur and Escape restores it; `vpos` sends nothing to the box; and `offset` is refused up front on a scope without analog offset |
| `test_scope_render.py` | The web scope's drawing arithmetic (`static/scope/render.js`, run under node): the credit window sized from the round trip, the continuous scroll of a rolling screen, per-column extremes that keep envelope pairs whole, zoom windows, math expressions, persistence that fades by elapsed time in steps an 8-bit alpha channel keeps, and an FFT that reads a 1 V RMS tone at 0 dBV in every window |
| `test_scope_role_gating.py` | Which actions a `scope` net and a `scope-channel` net accept: an instrument setting is carried out from a channel net, and a channel setting sent to the scope net is refused, naming the channel nets that would take it |
| `test_scope_rigol_daemons.py` | Starting the oscilloscope daemon for a Rigol scope: one per VISA address, found again rather than started twice, restarted when its capture card changes, stopped cleanly, refused with the reason for a missing binary or address; capture cards named by USB port and shared by every net on the scope; which daemon drives a net of each make, and which nets have a live view |
| `test_scope_rigol_driver.py` | A Rigol net's drivers through its daemon: the scope driver reaches the daemon for its address, autoscales and waits for it, sets the trigger path's coupling filter; the SCPI layer under the logic analyzer and bus decoders sends through the daemon on one connection per scope and reconnects once after a daemon restart; the factory gives each make its driver |
| `test_scope_stream_routes.py` | The scope stream ticket and its relay: a ticket for a PicoScope net or any of its channels from the box's daemon, a Rigol with a capture card from a daemon of its own, a Rigol without one and a scope no daemon drives refused with the reason, a net that is not a scope not found, a WebSocket path that works as a URL whatever the net is called, and TCP keepalive on an idle browser connection |
| `test_scope_trigger_coupling.py` | Trigger coupling kept apart from channel coupling: `trigger coupling` never changes the input path, and a PicoScope, which has no trigger filter, refuses it rather than applying one to the input |
| `test_scope_trigger_mode.py` | Who may change a PicoScope's trigger mode: `run()` keeps auto and normal, single-shot arms, and each trigger control sends only its own setting |
| `test_scope_ui_channel_nets.py` | The scope web UI sends each channel's controls to that channel's net, hides the empty-plot overlay for real, never shows a channel state it did not apply, hides the controls sidebar from the header button and from `sidebar off`, and drops a disabled channel's trace from the plot |
| `test_scope_ui_instrument_net.py` | The scope web UI routes each command to the net that owns it: device-wide settings and readbacks to the scope net, per-channel ones to the channel's net |
| `test_scope_ui_screenshot.py` | The scope web UI's Screenshot button saves the plot on its own colour with a line of settings under it, named for the net and the local time, and says so when there is nothing drawn to save |
| `test_scope_ui_stream.py` | The web scope's credit-paced stream and pushed state: one credit returned for each frame received, only the newest frame kept for drawing, extra credit for a slow round trip, every control following the daemon's state except a field being edited, and an unplug dropping the live session so a replug can Start without a stop first, taking the last trace off the plot, and resetting the header's trigger status, sample rate and points |
| `test_usb_scanner_picoscope.py` | PicoScope discovery in `usb_scanner.py`: every Pico Technology product ID is recognized, and the channel count comes from the device rather than from a static table |

#### CLI Unit Tests (`test/unit/cli/` -- 186 files)

| File | What it tests |
|------|---------------|
| `test_address_utils.py` | IPv4/IPv6/Tailscale/hostname validation rejecting schemes, ports, and paths |
| `test_agent_install.py` | `lager agent`: `install` writes the bundled skill at the repository root (or the user's home), the AGENTS.md block and the Cursor rule, and running it again changes nothing; an unedited old file is updated, an edited one is kept (exit 1) until `--force`, and a skill directory or rule lager did not write is refused; `uninstall` removes only what lager wrote and leaves the text around the AGENTS.md block as it was; Cursor has no user scope (exit 9); `status` reports installed, current and edited; every `guide` topic prints from the package |
| `test_agent_mode.py` | What a script or AI agent can rely on: `--output json` / `LAGER_OUTPUT` select JSON (the root option read from argv before parsing, a command's `--json` switching the process, no mode leaking between invocations); a failure in JSON mode is one error envelope on stderr, usage errors included, while text mode is unchanged; exit codes name the failure (not found 3, unreachable 4, timeout 5, locked 6) and stay clear of the pass-through codes; a confirmation exits 7 when declined and 8 when no one can answer (`LAGER_NONINTERACTIVE`, JSON mode, end of input), so `supply enable` sends nothing; bare `lager` without a terminal prints help instead of the REPL |
| `test_arm_command.py` | `lager arm` CLI: `read-and-save-position` and `disable-motor` send nothing until confirmed (or `--yes` is passed; a decline exits 7), `move`/`move-by` reject a `--timeout` past the box's 25 s cap before any request, listing arm nets takes no box lock, `get-acceleration` and `set-acceleration` (an omitted `--retract` is left to the arm; a readback mismatch exits non-zero), and the net name may be omitted before the subcommand |
| `test_audio_command.py` | `lager audio` CLI: what each subcommand sends the box (action, band parsed from `150-300` or `150,300` and refused when reversed or malformed, thresholds, unset options left out, the HTTP timeout widened past the listen time), `detect` and the `wait-*` commands exiting 0 for "yes" and 1 for "no" so a shell script can branch, `--json` output, no net listing the audio nets, and `record` writing the decoded WAV (to `NET.wav` by default, a failure when the box returns no audio) |
| `test_battery_tui.py` | BatteryTUI render output, command parsing, worker thread offloading, exit teardown, Ctrl+C |
| `test_binaries_9000.py` | `lager binaries add/list/remove` and `download_file` migrated to the box HTTP server on `:9000` |
| `test_ble_sniffer_command.py` | `lager ble-sniffer`: the capture payload with every option, the pcap downloaded from `/download-file` and the box copy deleted unless `--keep`, `--json` output, the start/poll/download sequence, follow results and warnings, Ctrl+C stopping the box capture and saving it (exit 130) and a second Ctrl+C exiting 130 without the download, a failed job with and without saved packets, `stop`, `status` with the last capture and an early stop marked, bad options and combinations refused locally with nothing sent, an unknown net, a failed download that keeps the box copy, and `status`. Also `scan` and `rssi`: the request payloads and default durations, `--channel` sent and named in the progress line and a bad or repeated channel refused locally, the job polled with no download or delete, the two table layouts (the advertising line with every item, a channel not heard), a name made printable and cut to width, `--json`, the warning for an address not heard, Ctrl+C printing the devices heard (exit 130) and a second Ctrl+C exiting with no file hint, Ctrl+C during the start, a failed job, bad options refused locally, the box lock, and `status` with the last scan or measurement |
| `test_ble_address_forms.py` | `lager ble` addresses: a Bluetooth address and a Mac Box's device UUID passed on, anything else refused naming both forms; the scan table's Linux layout unchanged and its address column widened so a Mac Box's UUIDs line up |
| `test_nonfinite_float_options.py` | Non-finite floats: `lager ble scan --timeout` and `lager arm move-by` `--dx`/`--dy`/`--dz`/`--timeout` (and `arm move --timeout`) refuse `nan` and `inf` as a usage error before any request; finite values are still sent |
| `test_finite_float_params.py` | The shared non-finite guards in `cli.core.param_types` (`parse_finite`, `require_finite`, `FiniteFloat`, `FiniteFloatRange`) refuse `nan` and `inf` and match click's `FLOAT`/`FloatRange` on every finite value, help text included; `dmm --range` and custom-driver float params refuse them too; and a sweep of converted options (supply `--ocp`/`--ovp`, solar, arm, energy, watt, gpi, uart, debug, blufi, usb, dmm, logic, scope trigger/stream/display/cursor) exits 2 on `nan` and `inf` with no request sent |
| `test_bluez_unavailable_hint.py` | A box host with no BlueZ: the raw `org.bluez` ServiceUnknown error an older box image sends is rewritten into the one remedy line, any other error is shown as sent, and the CLI and box copies of that line are pinned together |
| `test_box_command_error.py` | `box_command_error`: a 404 that means "net or instrument not found" must not also tell the user their box image is out of date |
| `test_box_lock_helpers.py` | Lock holder resolution, acquire/release/heartbeat, `LockSession.dissolve`, format_lock_user CI support, `lock_scope`/`_lock_held_by_self` identity matching across all four lock-path comparisons (check, pre-acquire probe, `previous_user`, and the conflict branch that decides whether to wait), the `_check_box_lock` refusal path, the holder that a resumed lock's heartbeat sends, and a `LAGER_LOCK_WAIT` that is not a number keeping the CI wait with one warning. Also the no-expiry sentinel: `--timeout 0` asks for a lock that never expires, and the auto-lock boundary tells that apart from a caller that states no TTL at all, which used to collapse into the 1800 s default |
| `test_box_request_failure_messages.py` | `echo_box_request_failure`: distinguishing a slow box-side op from a dead box |
| `test_box_ssh_identity.py` | Admin commands offer the `lager_box` key with keyless fallback (probe, pool, install/uninstall); key registration under `/etc/lager/authorized_keys.d`, de-registration on `uninstall --all`, and install's password-fallback removal. Also that `-i` does not cost the operator ssh's own defaults: `lager ssh` names `lager_box` first and then each default identity file present, in ssh's order, and passes no `-i` at all when no `lager_box` key exists |
| `test_boxes_add_all.py` | `lager boxes add-all` against a stubbed `tailscale status`: a changed IP and an IP another box already has each need a confirm or `--yes`, the box that had the IP is replaced so no two entries share one, and a saved user is kept |
| `test_ssh_auto_lock.py` | `lager ssh` acquires an ephemeral auto-lock for interactive and one-shot sessions, releases on exit or SSH failure, skips the pre-resolve lock check while acquiring, and keeps the foreign-lock pre-check when `LAGER_AUTO_LOCK_DISABLE` is set |
| `test_cmd_box_misc.py` | `lager instruments` (render, empty, unparseable, unreachable, two devices on one address listed once as a note), the hidden `authorize` alias delegating to `ssh-setup` with the same box, `lager terminal` with and without its dependencies, the PyPI check behind `box-config pip add`, and the uncalled `debug/service_helper.py` tunnel cache and `debug/tunnel.py` port handling |
| `test_dut_bench_json.py` | `lager dut show` and `add-doc`: a bench.json that does not parse, or is not a JSON object, stops the command with no write to the box; a valid file keeps its other keys after `add-doc`, and a missing file reads as empty |
| `test_cmd_bus_surface.py` | `lager i2c` / `lager spi` payloads: frequency suffixes, the default 7-bit scan range, address and hex parsing (split, separated, out-of-range, garbled), SPI word-size splitting and range refusal, per-call overrides, and a box error as a non-zero exit |
| `test_bus_frequency_overflow.py` | `lager i2c` / `lager spi`: an infinite `--frequency` (`inf`, `1e400`) refused as a usage error before the box, not a traceback |
| `test_cmd_comm_surface.py` | `lager usb`, `ble`, `blufi`, `wifi` and `router`: the endpoint and payload of every subcommand, malformed BLE addresses and short WPA passwords refused before the box, and `wifi delete-connection`, `router reboot` and `router reset` sending nothing unconfirmed |
| `test_cmd_power_surface.py` | `lager supply` / `lager battery`: the payload of every subcommand, output changes not sent unconfirmed, OCP/OVP reaching the instrument, a setpoint above its own OVP and an SOC above 100% refused locally, and a value-less setter being a read |
| `test_cmd_scope_logic_surface.py` | `lager scope` / `lager logic`: every measurement on the warm `:9000` path, `--display`/`--cursor` kept on the exec path, settings and cursor routing, stream status/stop, every logic action carrying `role=logic`, and out-of-range settings refused locally |
| `test_configure_docker_dns.py` | `configure_docker_dns`: daemon.json `dns` entries must be bare IPs or Docker refuses to start |
| `test_configure_docker_dns_rollback.py` | Rollback behavior of `configure_docker_dns.sh` when the DNS optimization fails, and that a run whose staged daemon.json already matches the current one installs nothing and restarts nothing. Two runs, so the second one recognizes what the first settled on |
| `test_custom_cli.py` | `lager custom` (list nets, list actions, run with string args, `--json`) and the `lager TYPE` short form built from the box's manifest through the real root group: typed options and ranges, `--box` / `--box=` / default box, cache hit and a stale cache refreshed, an unknown type, unreachable box or no box as "No such command", a built-in name never shadowed, `lager --help` never touching the network; plus a sync guard that every top-level command and net role is a reserved driver type on the box |
| `test_defaults_command.py` | `lager defaults`: add/list/delete/delete-all against a real `.lager`, saved boxes surviving every write, a default box that must be a saved box, each `--*-net` default read back through `get_default_net` (pins the watt-meter key mismatch as a strict xfail), and the net types a command reads that no option can set |
| `test_deploy_box_image_ref.py` | `setup_and_deploy_box.sh` and `_box_image_ref_for_version` agree on which versions have a published image, computed in one conditional so the two cannot drift; plus the anonymous GHCR digest resolution and the `LAGER_BOX_IMAGE` handoff to `start_box.sh`. The deploy's image and container handoff runs for real with ssh stubbed: the image is pulled before the containers stop, the build cache is cleared and the image handed to `start_box.sh` only after a successful pull, a miss builds with the cache kept, and a stopped daemon ends the deploy first. The generated pull command runs against a fake docker. Also the second prune that reclaims the replaced image once `start_box.sh` tags the new one, pinned by count and order, and `LAGER_BOX_IMAGE_PULL` resolving to the same on and off words `lager update` reads |
| `test_default_deploy_version.py` | `lager install` and `lager update` with no `--version` deploy the release tag of the CLI (`v{__version__}`), not `main`: the tag resolves as a tag and has a published image, install hands it to the deploy script and says so while an explicit `--version main` is passed through unchanged, install's closing hint matches what was installed, `/etc/lager/ref`'s ref name is read past banner noise, and a defaulted update stops before the rollback prompt so `--yes` cannot downgrade a box |
| `test_deployed_ref.py` | `/etc/lager/ref` records which ref produced the box's code (`<ref>@<sha>`), so a branch deploy is distinguishable from the release tag it shares a version number with; the release-tag predicate is pinned against `resolve_version_ref` so the two cannot drift, and a box reporting no ref renders exactly as before; `lager install` records version, ref and build-hash through update's writer, reads the version back, and exits non-zero when a write fails |
| `test_debug_auto_connect_gate.py` | `_auto_connect_if_needed` gates on the target answering, not on a live gdbserver: a confirmed attachment skips the connect, an absent target forces a reconnect rather than proceeding, and an inconclusive answer falls back to server liveness so a working session is never torn down. Covers `_is_connected` and `_target_attached`, which had no direct tests |
| `test_empty_write_and_memrd_length.py` | `lager i2c write` with empty DATA (`0x`), an empty --data-file, or no data exits 2 and sends nothing; `lager debug memrd` with a LENGTH of 0 or below exits 2 before any box call |
| `test_debug_flash_erase_reconnect.py` | `lager debug flash`'s default erase step: no reconnect between `/debug/erase` and `/debug/flash`, a failing `/debug/connect` cannot abort the flash, and the verdict of both `flash` and `erase` follows the programmer's own output rather than reporting "Flashed!" / "Erase complete!" unconditionally. Also that a failed erase prints the box's own error, with its `Erase failed:` prefix shown once. And `--erase-start` / `--erase-size` on both commands: parsed to integers (`2M`), refused before any box traffic when half a pair, combined with `--no-erase`, negative, past 4 GiB, or outside the DA1469x window; refused on a box whose `/health` lists no `erase_range` feature, while a `/health` that times out, refuses, or returns a 5xx is retried and then reported as unreachable rather than as an old box, with nothing sent; the range the box reports printed after `Erase complete:`, with the old line kept for a box that reports none. Also `health` printing the service's `features` line, `none reported` for a box that has none. Also that a J-Link programming failure (a failed RAMCode download, as a DA1469x bench printed it, with `Downloading file` before it) fails the flash even beside programmed-evidence lines, and that the box's `programmed` / `error` verdict is used when present, with the text read for an older box. Also that a probe Commander cannot use at all, as a second J-Link client left it, fails the flash and its pre-erase and the erase command, winning over `Downloading file`, and that a `Downloading file` with no `Flash download` line after it fails the flash while a skipped already-matching bank does not. Also that a J-Link flash that never loaded a file (the banner and nothing else) fails, a box's `JLinkExe exited` line is named, and an erase J-Link started and never confirmed fails. Also that `LAGER_JLINK_REQUIRE_EVIDENCE=0` on the CLI side is sent with flash and erase (and nothing extra by default) and relaxes an older box's text verdict, but not its failure lines. Also that `flash` with no image option, or with two, is refused before any box traffic, so it never erases a part it will not program Also: `--halt` asks the box not to run the new firmware |
| `test_debug_json_stdout.py` | `lager debug memrd --json` writes only JSON to stdout: the auto-connect progress lines go to stderr, so the output parses when the command had to connect first |
| `test_debug_service_client_auth.py` | Gateway auth on the debug service client |
| `test_devenv_config_commands.py` | `lager devenv mount` / `env`: editing project-local `.lager` volumes and environment keys |
| `test_devenv_terminal_docker_args.py` | `docker run` args for `devenv terminal` and `exec`; regression for the `--group` bare-flag bug |
| `test_docker_install_diagnosis.py` | The Docker install step names the command that failed and its exit status, instead of one generic error for an eight-command `&&` chain -- the chain is rendered from the sudo session the way the deploy renders it and EXECUTED under `bash` and `sh`, so the escaping is covered rather than just matched as text, and the later Docker check runs no sudo; `ssh_t`'s stderr filter is synchronous, so the real error cannot land after the caller's generic line (the async form lost the ordering in 26 of 200 runs); its one run-scoped capture file survives a Ctrl-C and reports a TMPDIR it cannot write; and the printed recovery instructions match the chain they replace, including `systemctl enable` |
| `test_dmm_command.py` | `lager dmm`: function, `--range`, `--nplc` and `--sensor` forwarded to the box's `measure` action with a timeout past the box's, bad input refused locally, overload and `--json` output, `--errors` and `--idn`, a lone function token read against the default net unless a DMM net has that name, and the function list kept in step with the box's |
| `test_drivers_cli.py` | `lager drivers list/show/install/remove` and `lager nets add-custom` against a fake box: the bundle zipped and PUT with its helper files, replace asking first, local checks for a missing manifest or `driver.py`, the manifest cache cleared on change, remove refused while nets use the driver and forced, an old box told to update; add-custom saving typed params, refusing unknown or missing settings, a base net that is missing or of the wrong role, and an existing name |
| `test_energy_box_option.py` | `lager energy --box <BOX>` lists nets on the named box, and a group-level `--box` serves `read` and `stats` unless they name their own; a `--duration` of zero or less is refused before the box is contacted |
| `test_energy_null_reading.py` | `lager energy NET read` and `stats` with a null reading (the box's NaN/infinity) anywhere in the reply, or a null reply, exit 1 naming the missing reading instead of a TypeError or KeyError traceback; finite readings still print and `--json` keeps the null |
| `test_hsm_cli.py` | `lager hsm`: the password comes from `--password-stdin`, then `LAGER_HSM_PASSWORD`, then a hidden prompt, and no subcommand has a `--password` option; `delete` and `reset` confirm (and refuse `--password-stdin` without `--yes`); the request each subcommand sends; `sign` data and output forms; the CLI choice lists match the box driver |
| `test_etc_lager_perms_helper.py` | `cli/deployment/security/etc_lager_perms.sh`, the root-owned helper that replaces install's `sudo find` and recursive `sudo chown`: the REAL script runs under `sh` with the real `find` and a recording `chown`. Everything under `/etc/lager` goes to uid 33 and the caller's group except `authorized_keys.d`, which is pruned; every `chown` carries `-h`, so a symbolic link's target is never re-owned; and any argument, a caller that is not root, and a group that is not a plain number are each refused before anything is touched |
| `test_install_sudo_handoff.py` | `lager install` hands the deploy script the box-config sudoers text in its environment, so one sudo session writes both files: the text is exactly what the other writer installs, a name that is not a plain unix username gets nothing, and a stale variable in the operator's shell is never inherited. Over a faked transport, install opens no terminal when the grant is already live, and warns of a prompt only on the branch that prompts |
| `test_install_terminal_precheck.py` | `lager install --ip` asks the box `sudo -n true` before deploying when stdin is not a terminal, and an ssh failure is not taken for sudo's answer |
| `test_docker_start_limit.py` | The installer must not trip docker.service's `StartLimitBurst=3`: one service start per step, `reset-failed` before every restart, and `start-limit-hit` diagnosed as itself rather than a bad daemon.json |
| `test_diagnose_classify.py` | `lager diagnose` classification decision tree for one-line user diagnosis |
| `test_diagnose_classify_jlink.py` | `lager diagnose` J-Link classification from `/diagnose/usb` + `/diagnose/jlink` payloads |
| `test_diagnose_classify_usbhub.py` | `lager diagnose` USB hub classification from `/diagnose/usbhub`, including the wedged hub that sysfs and lsof both call healthy Also that an unsupported hub vendor gets its own permanent-state classification instead of the transient BUSY one, which told people to rerun when idle for a condition that never changes. Also that an endpoint that times out or errors is reported as unreachable, not as one the box does not serve. |
| `test_error_mapping.py` | map_system_error errno mapping [16/19/110] to actionable headlines and actions |
| `test_exec_container_ci.py` | Which runner `lager exec` picks: a container-based CI job runs the command in place and spawns no `docker`, while a Jenkins agent, a bare `CI=true` runner and a developer's machine still assemble the `docker run` line. Pins the regression where the in-place runner was lost in the move to `cli/commands/utility/exec_.py` and `is_container_ci()` was left as dead code -- neither runner had a test. Also the absence of a chdir, `--env` / the `environment` key reaching the child, exit-code propagation, `LAGER_CI_OVERRIDE`, the `/bin/bash` fallback for an absent or empty `shell`, and the warning for container-only flags |
| `test_gateway_auth_web.py` | Browser sign-in (`lager login --web`, contract §3.4) against a fake auth server and a fake browser: the loopback callback ignores a wrong `state`, paste mode opens no listener, and the exchange sends the PKCE verifier only to the auth server |
| `test_gateway_auth_refresh.py` | Gateway-auth refresh margin scaling with token lifetime -- pins the refresh-storm fix. Also `min_remaining_fraction`, the early refresh before a viewer link: refreshed once below the fraction, kept above it, single-flight under concurrent callers, the failure memo, and never for a pinned token or with no stored login |
| `test_gateway_auth_shared_file.py` | The gateway login shared with a container through a single-file mount: saves keep the inode and never truncate first, a read caught inside another process's write is retried, and `lager devenv terminal` / `lager exec` create the file before mounting it |
| `test_gateway_invocation_headers.py` | The request-identification headers (contract §6.5) inside a stand-in `lager` command: `Lager-Command` names the command path and never its arguments, rides with a pinned or stored token and never to a plain box, is left out for the bare program, and drops characters that could break a header; one `Lager-Invocation-Id` per process, shared with `DirectHTTPSession`; nothing is added outside a command |
| `test_gateway_tunnel.py` | `cli/gateway_tunnel.py` against a fake gateway on real sockets: the CONNECT handshake, a splice in both directions including a 4 MiB payload and bytes that arrive with the response head, several clients at once, a freshly resolved token on each connection (pinned tokens too), a listener on 127.0.0.1 only, and a taken local port naming `--local-port`. Each refusal maps to its own message: 401/403/503 with the discovery header go through `handle_gateway_denial` (with the first-contact retry), a 403 without it is a port the gateway will not tunnel, a 502 drops only that connection, and a plain box's 501 is unsupported. A debug-service port that refuses TCP drops one connection, keeps a plain box on the direct route, and is reported on a gated one. A gateway-side close is reported once and the listener stays up. `choose_route` tunnels on a 200, never probes the debug port of a box not known to be gated, and reports a known-gated box's old gateway as needing an update; the old-gateway refusal is its own `GatewayCannotTunnel` class |
| `test_gateway_upstream_error.py` | A gateway's `502` + `X-Gateway-Error: upstream_unavailable` (contract §7) raises an error naming the service behind the gateway, whose first fix is to retry in a few seconds (the service may be restarting itself) with update/reinstall only if it keeps failing, from the session response hook and from direct box requests, that is also a requests ConnectionError so the lock check and acquire still treat the box as unreachable (an install onto a box with no lager container proceeds), while a plain 502, another gateway error code, a success and a header-less stand-in are left alone. The lagernet query behind the install/update warning: a container left on lagernet with no `control_plane.json` is named, lager's own containers and an unrelated reply are not. `lager install` names a port conflict (exit 5) instead of a bare failure and warns about a gateway without config before deploying. No product name in either module |
| `test_gdbserver_tunnel.py` | `lager debug <net> gdbserver` on a plain box still prints `<box>:<port>` and returns; on a gated box it prints `localhost:<port>` (never the box address, in the `already_running` branch too) and serves the tunnel in the foreground until Ctrl-C without stopping the server. Also `--local-port`, a taken port failing before any address prints, `--json` carrying a `tunnel` object, `--quiet`, `--no-tunnel`, a fatal refusal exiting 1, `--rtt` / `--interactive` / `--reset` alongside the tunnel, an old gateway failing the plain command but not an RTT stream, and `disconnect --keep-server` deciding from the recorded mapping without a probe. A gateway that cannot tunnel is a warning, not a failure: the server started, exit 0 with or without `--no-tunnel`, no address that would not connect, no tunnel opened, `gdb_port_reachable: false` in JSON; a gateway that cannot reach the server still fails |
| `test_gdbserver_interactive_rtt.py` | `gdbserver --rtt --interactive`: the flag is rejected without `--rtt`, the streaming leg moves to the `/rtt` WebSocket, and plain `--rtt` still uses the HTTP stream; `--duration` becomes the box-side stream timeout and is refused without `--rtt` or with `--interactive` |
| `test_group_box_fallback.py` | A group-level `--box` in `lager battery`, `lager scope`, `lager logic` and `lager usb` reaches a subcommand that names no box, including through a nested group such as `scope NET measure vpp`; a subcommand's own `--box` wins, and no box anywhere still means the default. Also `group_box` itself: the nearest enclosing group's `--box` wins |
| `test_json_read_commands.py` | The read commands an agent orients with print one JSON object on stdout: `hello` (version, ref kind, online), `boxes`/`boxes list` (per box: version, status, reachable, lock holder; no live table), `instruments` (ambiguous addresses flagged), `nets` (each net's purpose, DUT connection and test hints), `supply state`/`battery state` (the box's structured state), `debug status` and `defaults` (with `LAGER_BOX`); each follows `--output json`, failures are envelopes (unreachable 4, missing net 3), text output is unchanged, and the global JSON mode never approves a `debug erase` |
| `test_measurement_null_reading.py` | `lager adc`, `thermocouple`, `dac`, `watt` and the `lager eload` mode commands exit 1 with an error naming the quantity, not a traceback, when the box sends `"value": null` for a NaN or infinite reading (or a null field, or a null value, in `watt ... all`) |
| `test_negative_count_args.py` | `lager spi read`/`transfer` with a negative NUM_WORDS and `lager debug gdbserver --rtt-channel -1` exit 2 before any box call; 0 and positive values still pass |
| `test_net_9000_migration.py` | Tier-1 net CLI commands (adc, dac, gpi, gpo, spi, i2c, watt, energy, ...) driving the box `:9000` API |
| `test_net_name_url_path.py` | A net name with `#` or `?` reaches the box whole: `lager router add-net`, `lager nets delete` and the Net Manager save quote it in the `/nets/<name>` path, so no other net is deleted as a rename or in its place |
| `test_net_tui_assign.py` | Custom-device assignment TUI helpers; per-device uart tty preference over the shared channel map |
| `test_net_tui_ftdi_channel.py` | TUI FTDI channels for FT2232H/FT4232H gpio/i2c/spi nets: one Add row per channel and pin (A-D for gpio on an FT4232H, A-B for i2c/spi and the FT2232H) at launch and on rebuild, every offered channel accepted by `nets add --interface`, no channel on an FT232H, the channel in every duplicate key and row key (a saved C:1 hides only the C:1 row, no interface counts as A), `params.interface` saved and kept on edits, and saved records identical to `lager nets add-batch`'s |
| `test_net_tui_labjack_pins.py` | TUI LabJack pin dialog (prefill/revert/legacy-channel preservation) + combined name+pin editor behind the Add-row pencil, dismissable notices. Also the LabJack U3: its own pin list and defaults in the dialog and the helpers, its analog FIO0-FIO3 refused, and its default SPI span counted as claimed |
| `test_net_tui_metadata_preserves_record.py` | TUI metadata edits merge into the stored record instead of replacing it with a partial one |
| `test_net_tui_uart_guard.py` | UART net save validation rejecting bare interface indices and empty pins |
| `test_net_preflight.py` | Host-networking pre-flight: the ufw-allow parse against real `ufw status` output, refusal when the interface carrying the operator's own connection is not admitted, interface-scoped remediation rather than a blanket open, gateway port-collision refusal, and refusal when the box cannot be probed. Also that rules are read in ufw's first-match order, so an allow appended behind the blanket deny does not admit; address family and source scoping; and the refusal for an unreadable ufw, which names the exact `sudo -n <path> status` and prints a visudo-checked grant for a file Lager does not own |
| `test_nets_add_ftdi_interface.py` | `lager nets add --interface`: the channel saved as `params.interface`, and refused for a channel the part lacks, an I2C/SPI net on a non-MPSSE channel, a non-FTDI instrument, and a debug net (pointed at the `@B` suffix). Also that the channel is part of a net's identity -- the same pin on two channels is two nets, no interface compares as A, a hand-saved `1` equals `B` -- that a second debug net on another channel suffix is accepted while a single-target probe keeps one, and that the CLI's channel tables agree with `box/lager/util/ftdi_url.py` |
| `test_nets_ftdi_acbus_gpio.py` | FTDI ACBUS pins (AC0-AC7, 8-15) refused for gpio nets by `lager nets add` and `add-batch`, skipped by `add-all` and the TUI when an older box still offers them, and no longer offered by the box scanner; ADBUS pins and other roles unchanged |
| `test_nets_add_labjack_pins.py` | LabJack I2C/SPI arbitrary pin selection via --sda/--scl/--cs/--sck/--mosi/--miso |
| `test_nets_add_all_names.py` | `lager nets add-all` naming: a four-channel scope gets `oscilloscope1` and `scope1`-`scope4` with no duplicate, a name saved under another role is not reused, and a second scope continues the indices |
| `test_nets_add_coverage.py` | `lager nets add` accepts the instruments the scanner detects (DP832, E36312A, SPD1168X, USB-202, Phidget, J-Link Base Compact) and refuses a U3's FIO0-FIO3 as custom pins; `add-batch` saves `params` (LabJack pins, FTDI channel) and a uart device path, and saves nothing when any record has an unknown key, a bad `params` value, an unsupported role or an ambiguous address. `--jlink-script`/`--openocd-config` store the script base64 once, and refuse a file that is already base64 (a copy of the `saved_nets.json` field) or both flags together |
| `test_nets_add_roles.py` | Role-token normalization converting legacy supply/batt to power-supply/battery. Also channel-rejection messaging: a rejected channel names the valid ones, a U3 high-voltage pin is pointed at AIN0-AIN3, and add-batch applies the same check while staying permissive for hardware the scan does not find. Also that add-batch creates a Siglent SPD1168X `power-supply` net with an explicit instrument at a LAN or USB address and refuses other roles |
| `test_nets_assign.py` | `lager nets assign` flow with custom-device backend and net creation. `--list` shows a cable's product and durable path (by-id, or by-path when the cable has no serial), and still renders records from boxes that predate those fields |
| `test_nets_cache_invalidation.py` | Every `lager nets` and Net-Manager write drops the box's cached `lager debug` nets, so `flash`/`erase` stop sending the old J-Link script; a broken cache never fails the command |
| `test_nets_channel_display.py` | `lager nets` Channel column rule for uart nets carrying a durable `live_path` |
| `test_nets_debug_scripts.py` | Smart `lager nets set-script` auto-detection and probe/file reconciliation |
| `test_nets_dual_role_notice.py` | Dual-role single-channel chips (Keithley 2281S, EA PSB, DP711): second role offered with a warn-once notice instead of a hard block, FT232H keeps the block, batch conflicts count selected rows only |
| `test_nets_multi_device.py` | Two devices of one model: address ambiguity, not model name, decides whether nets can be created |
| `test_nets_power_up.py` | `lager nets set-power-up` and `apply-power-up`: several nets in one call, `none` clears, the level is required and checked, one bad net refuses the whole call; `--check` exits 1 on drift and only reads, `--dry-run` never applies, a write asks first and passes `--allow-undeclared`, an in-sync box writes nothing, a device error fails the run; `nets show` prints the level, `add-batch` accepts and validates `power_up`, and a TUI metadata edit keeps it |
| `test_nets_set_capture.py` | `lager nets set-capture`: the only capture card attached is paired, several are told apart by `--port`, an absent one is refused, `--clear` unpairs every net on the scope, one pairing per scope, and a PicoScope needs none |
| `test_nets_state_display.py` | `lager nets state` State column rendering, including the dash shown for a net whose state is unknown |
| `test_nets_tui_startup.py` | Nets TUI startup regressions: mixed net types, empty state, unsaved placeholders |
| `test_non_object_reply_bodies.py` | A box reply that is not a JSON object (an HTML page, a JSON array) gives `lager python --continue`, `lager python --console` and `lager router add-net` their own error instead of a Python traceback; `lager uart --sessions` exits 1 on such a reply or an error status instead of reporting no sessions |
| `test_output_channel_split.py` | `OutputHandler`, the decoder for objects a `lager python` script sends with `lager.output()`: an object whose header or body arrives over several stream frames (the box reads the channel 1024 bytes at a time) is decoded once complete instead of hanging the CLI |
| `test_performance_improvements.py` | Config caching, connection pooling |
| `test_power_group_box_option.py` | A group-level `--box` in `lager supply` and `lager eload` reaches a subcommand that names no box, and a subcommand's own `--box` wins |
| `test_python_auto_lock.py` | `lager python` auto-lock wrapper idempotency, atexit, and heartbeat thread |
| `test_python_breakpoint_session.py` | Breakpoint client request shapes for continue_python/breakpoint_status endpoints |
| `test_python_stop_signals.py` | `lager python` stop handlers cover SIGINT, SIGTERM and SIGHUP on both registration paths, and restore every one; asserts real signal dispositions rather than recorded calls |
| `test_python_detach_lock.py` | The CLI hands a detached run's lock to the box only when it freshly acquired that lock -- never a resumed reservation -- and arms the lapse TTL only once the box confirms it is heartbeating, so an older box that ignores the handoff keeps today's eternal hold instead of letting the lock lapse under a running job |
| `test_python_exit_codes.py` | `normalize_exit_code` maps a signal death (`-9`) onto the 128+N convention `SIGKILL_EXIT_CODE` is written in, so a timeout kill reports 137 rather than 247, and never returns a negative code to `sys.exit` |
| `test_read_only.py` | `LAGER_READ_ONLY=1` runs only read commands: an actuate, admin, interactive or unclassified command (`supply enable --yes`, `gpo`, `python`, `terminal`, `defaults delete-all`) exits 10 with the `read_only` envelope and sends nothing to the box; `supply voltage` with no value and a bounded `uart` read still run, `uart --send`/`-i`/`--force` are refused and named; `--help` still works; off values do not enforce; the argument rules name real parameters |
| `test_readonly_under_lock.py` | Read-only commands under another holder's box lock, run through the root CLI with only HTTP faked: each command on the read-only list prints one note and proceeds without taking the lock, a representative set of state-changing commands (including `nets state`) still refuses, for a user lock and a CI lock, and `lager nets` checks the lock for a saved name, a raw IP and the default box alike |
| `test_resolve_box_locked.py` | `resolve_box_locked`: acquires an ephemeral lock on resolution, stashes the release on the context, passes through under `LAGER_AUTO_LOCK_DISABLE`, and reports `already_ours` for a lock we already hold. Pins the holder via `get_lock_holder` and forbids real HTTP, so the result cannot depend on whether it runs on a laptop or a CI runner |
| `test_empty_box_name.py` | An explicit `--box ""` (or whitespace-only) is refused rather than silently resolving to the DEFAULT box, in BOTH `resolve_and_validate_box` and `resolve_and_validate_box_with_name` -- they duplicate the resolution logic, so a guard in one would leave the other's callers still defaulting. Also pins the half that must not change: `None` still means "not given" and falls back to the default |
| `test_empty_box_everywhere.py` | `--box ""` is refused by every command that picked its box before the shared resolver (update, ssh, binaries, nets, box-config, arm, spi, i2c, logs, install, uninstall) and never falls back to the default box; an AST guard flags a new `if not box: box = ...` or `x = box or ...` under `cli/commands` |
| `test_run_record_client.py` | The client's half of the run record: `--env` values redacted from argv, `--label` parsing, the log hash matching the box's framing, `repoPath` mapping each uploaded file back to the Git repository (including the renamed `main.py` and `--add-file` extras), and `lager python` saving the record, warning on a mismatch, staying silent against a box without records, exiting non-zero when the stream ends with no exit code, refusing an unset `--passenv`, and printing the box's own reason for an HTTP error (a collected box's 503) in place of the generic hint |
| `test_zip_dir_venv_exclusion.py` | `zip_dir` (the `lager python` and `lager drivers install` upload): Python virtual envs left out wherever they sit under the project or an included directory, whatever the current directory |
| `test_zip_dir_contents.py` | `zip_dir` (the `lager python` and `lager drivers install` upload): the size cap refuses a total over it and accepts one exactly at it, included directories count toward the same cap, `.pyc` files left out, each file's Unix mode (executable bit) kept |
| `test_simple_hdlc.py` | `cli/simple_hdlc.py`: the CRC-16/CCITT-FALSE checksum pinned to the values of the PyCRC implementation it replaced, HDLC encode/decode round trips including escaped flag and escape bytes, and a corrupted CRC reported as an error frame |
| `test_sort_utils.py` | `natural_sort_key` (box, devenv command and net TUI ordering): number runs compare as numbers, letters compare without case, names that start with a digit sort without a type error |
| `test_socketio_sigint.py` | All four socket.io clients are built with `handle_sigint=False` and leave the process SIGINT handler alone; `disconnect_bounded` returns within its timeout from a peer that never closes; Ctrl+C in a UART session still sends `stop_uart` and disconnects |
| `test_spi_fill_and_erase_range.py` | `_parse_fill_byte` behind `lager spi --fill` (hex only with a `0x` prefix, decimal otherwise, anything else refused) and `_format_erase_range`, the inclusive `0xSTART-0xEND` range and MiB / KiB / bytes size printed after `Erase complete:` |
| `test_ssh.py` | SSH ensure_lager_box_keypair and key_auth_works helpers |
| `test_ssh_user_by_ip.py` | `lager ssh` and `lager update` log in as the user saved for the box, whether `--box` names it, gives its IP, or is left to the default box |
| `test_supply_tui.py` | SupplyTUI render output, command parsing, worker threads, connection failure, exit teardown, Ctrl+C |
| `test_tui_copy_or_quit.py` | `CopyOrQuitMixin`, the Ctrl+C handler shared by the battery and supply TUIs: a selection in the focused widget is copied first, text selected elsewhere on the screen is copied when the focused widget has none or nothing is focused, and only with no selection anywhere does it quit; the binding is a priority `ctrl+c` |
| `test_uart_bounded.py` | Bounded `lager uart` reads end on their own: `--until` exits 0 on a match (also across chunks), `--duration` exits 0 when time runs out or 5 when an `--until` pattern never appeared, `--max-bytes` truncates and stops, `--send` writes one line before reading, the box ending the session first exits 1, an unbounded read is unchanged, and `-i` with a bound, `--send` alone, or a bad regex are usage errors |
| `test_uart_echo_match.py` | Interactive UART drops the line after a command only when it is the device's echo of that command (CR/LF, ANSI escapes and a leading prompt ignored), so a device that does not echo keeps its reply, a reply without a line ending is shown at once, and `--no-echo` turns the filter off |
| `test_uart_lager_error_passthrough.py` | An actionable error raised while a `lager uart` session starts, such as the no-termios error for `-i`, reaches the user with its cause and fixes: the WebSocket client does not swallow it, and the connect retry loop neither retries it nor rewrites it as a WebSocket connection failure |
| `test_uart_session_release.py` | UART teardown releases the box-side session on every exit path (including Ctrl+C, and when the session never came up), never skips the disconnect that follows, and reports a held net with the take-over command; plus the connect banner keeping a by-id device path readable |
| `test_uart_ws_status_events.py` | CLI handling of box-side `uart_status` events when a UART device re-enumerates |
| `test_update_check.py` | The daily PyPI update check (`cli/update_check.py`): versions compare numerically (1.10.0 above 1.9.0), a fresh cache answers without a fetch, an unreachable PyPI falls back to the cached version, and the notice shows at most once a day and only for a newer release |
| `test_update_deps_preview.py` | `lager update --check`'s build-cache line never promises a cached build the rebuild gate would override — a pending layout flatten is a certain rebuild, and an unmeasurable build hash is reported as unknown rather than as a valid cache |
| `test_update_fetch.py` | `lager update`'s fetch command line: the tag refspec is forced, so a box holding a tag that points somewhere other than origin's can still be updated; the `LAGER_FETCH_RC=` marker still precedes the divergence count |
| `test_update_fork.py` | `lager update --fork` / `lager install --fork`: the fork is fetched by URL into `refs/lager/fork/` (never `origin`, never a named remote, never `refs/tags/`), unfiltered and prompt-free; fork and version values are validated before any SSH; a fork never pulls the GHCR image and is recorded as `<owner>/<repo>:<ref>`; `lager hello` flags it; the deploy script's bash resolver agrees with the Python one; output without `--fork` is unchanged |
| `test_update_flatten.py` | `lager update` sparse-checkout flatten: deletions propagate, root entries preserved, and the docker-build hash covers the source tree |
| `test_update_probe.py` | `lager update` probe script modprobe/usbtmc detection and output parsing, and the re-derivation that runs after the checkout. The probe reads the tree as it was before the pull, so a blacklist file changed by a release reads as current until that state is read again Also: the probe reports `uname -s` (run under `sh`), and a Mac with no saved record that answers Darwin gets the Mac update instead of the Linux steps |
| `test_control_flow_exits.py` | `ctx.exit()` survives the broad handler of its own try block: `lager update --check` exits 2 (not 1) with no traceback, plus the `tools/check_control_flow_handlers.py` gate and its own detection cases, including a control-flow handler ahead of the broad one that does not re-raise |
| `test_update_secret_ownership.py` | `lager update`'s secret-file ownership repair, run as real shell against a throwaway directory with a recording `sudo` stub. Also that its list names the MCP token path the box's `constants.py` names |
| `test_box_config_mcp_token.py` | `lager box-config mcp-token`: `enable` and `rotate` show the token once with a client entry that carries it, `status` shows a state and never a value, `rotate` and `disable` confirm before they reach the box, and a reply that does not parse is never echoed -- the shared `_parse_response` prints the raw reply, which for these verbs holds the token |
| `test_box_config_audit_filters.py` | `lager box-config audit` filter input: a `--since` reaching back past year 1 lists every entry instead of raising OverflowError, and a negative `--tail` is refused (exit 2) before the box is asked, since the box clamps it to 0 and returns everything; a malformed `--since` is refused before the box is resolved, and an entry timestamp with no offset is read as UTC; a reply that is not an object, an `entries` value that is not a list, or an entry that is not an object lists no entries instead of a traceback, and a box_config.json that holds valid JSON but not an object is an error naming the file for `show`, `mount list`, `sysctl list`, `diff` and `status` (never read as empty), while `diff` still reads a non-object applied snapshot as none |
| `test_usb_command_errors.py` | `lager usb <net> <command>` error wiring: a 404 for a missing device must not be reported as an out-of-date box image |
| `test_usb_cycle_command.py` | `lager usb <net> cycle|recover` wiring: off-time reaches the box, no client-side default that could drift from the box's, and the client budget outlasts the longest legal cycle. Also that a cycle whose device did not come back exits 1, read from an old box's `reconnected: false` too |
| `test_usb_group_json.py` | `lager usb`'s group-level `--json`, before or after the net name, puts the subcommand in JSON mode; without it the subcommand stays in text mode |
| `test_user_facing_messages.py` | Messages that stated something untrue: `lager debug gdbserver`/`disconnect` name the GDB server of the net's backend, the `lager nets state` old-box note names 0.34.0, and the host-networking warning links a docs page and heading that exist |
| `test_value_without_net.py` | `lager dac 3.3` and `lager gpo high` with a default net set: a lone value is the value, not a net name, unless a net of that role has that name |
| `test_version_skew.py` | Version skew warning when CLI minor > box minor with per-process caching |
| `test_watt_subcommands.py` | `lager watt` NetGroup reading power/current/voltage/all over the box API, refusing a `--duration` of zero or less |
| `test_ws_diagnose.py` | WebSocket failure message generation pointing to instrument vs. box based on health |
| `test_box_lock_command.py` | `lager boxes lock`/`unlock` command layer: the no-expiry reservation body (`holder_type`/`ttl_seconds`), exit codes on 409/403, `--force`, the Docker-root warning, and unlock sending the stored holder for a lock the CLI counts as ours (not for a `ci:generic` sibling; the plain user when the lock read fails; `--user`) |
| `test_logs_command.py` | `lager logs` runs every SSH call through the shared runner, so it uses the box's saved user and the lager_box key; `logs docker`'s remote script, run under bash with stub `docker`/`sudo`, prints each size, says when `sudo -n` needs a password, and exits 3 when docker fails |
| `test_lock_holder_matching.py` | `holder_is_ours` is the one lock-holder comparison: its truth table (scope, plain user, the email of a four-part holder from another tool, `ci:generic` refused for unlock), `holder_email`, `heartbeat_holder`, the acquire decisions using the same rule, and AST scans that fail on a raw holder comparison, a stray `lock_scope` call, or a heartbeat that does not send `heartbeat_holder(...)` |
| `test_boxes_live_listing.py` | Concurrent `lager boxes` listing: the fan-out is parallel (asserted with a `threading.Barrier`, not a stopwatch), an unanswering box is abandoned at the deadline rather than hanging the command, gateway denials stay counted apart from unreachable boxes for every `denial_label` verdict, each probe's gateway retry inherits that probe's timeout so it cannot outlive the deadline, only the bare version is cached and only from the calling thread, plus the repaint arithmetic (line truncation, over-tall fleets falling back to a single print, a settled table repainting no further) and the waiting indicators (`locked by` present from the first frame, the wheel visiting every glyph, an outstanding box still repainting as it turns, a resolved row dropping it) and the `gateway_auth` thread safety it depends on -- single-flight refresh so a fan-out cannot spend Stout's rotating refresh cookie N times, and atomic store writes |
| `test_config_roundtrip.py` | `cli/config.py` JSON<->ConfigParser round-trip, legacy-key migration, `read`/`write_lager_json`, `expand_devenv_path`, `get_debug_script_for_net`; a `.lager` whose top level, DEVENV or DEBUG is not a JSON object reads as empty, and `get_devenv_json` refuses it with a LagerError |
| `test_config_includes.py` | `get_includes_from_config`: relative sources resolve against the `.lager` directory; non-string sources and a non-object JSON root are skipped instead of crashing |
| `test_impl_host_importable.py` | Every `cli/impl/*` module must import with `box/` off `sys.path` and `lager` blocked -- they ship in the wheel but the box tree does not, so a module-level `import lager` breaks them on any pip install |
| `test_import_surface.py` | Import guards: `cli/status.py` needs pymongo's `bson.decode`, and `termios`/`tty` must stay optional (simulated via a `meta_path` finder) |
| `test_impl_script_dispatch.py` | Every `run_backend`/`get_impl_path` call site names an impl script that exists on disk, against a two-sided `KNOWN_MISSING` baseline (now empty, #261); plus `get_impl_path` subdir/root resolution, its raise-on-missing behavior, and that the formerly-dead `lager logic` subcommands reach the backend |
| `test_instrument_role_tables.py` | The three instrument role tables -- the box's `SUPPORTED_USB` and `CHANNEL_MAPS`, the CLI's `INSTRUMENT_NET_MAP` -- agree for every instrument; a channel advertised for a role the CLI will not create a net for is a silently unusable capability. Also that every instrument the scanner detects has a `lager nets add` entry |
| `test_logic_dispatch_actions.py` | Every action `lager logic` sends is one the impl script it targets actually handles -- the contract that broke in #261, which a file-existence check cannot see (the pulse-width pair named an existing file with an action it does not register) |
| `test_lease.py` | `lager lease` and `lease_client.py` against an in-process fake lease server: server, credential and organization resolution; the 409 reasons as exit 75; the leased box and lock holder reaching a real child process; renewals, a lease ended mid-run, a failed release, and exit-status pass-through |
| `test_login_commands.py` | `lager login`/`logout`/`whoami`: display-name fallback, MFA prompt wiring, logout URL rstrip, and the `whoami` wording for an active, expired, unchecked or pinned-token session |
| `test_whoami_session_check.py` | `whoami` checks an expired session by renewing it through `access_token_for`, against a fake auth server: a renewal is active and saves the rotation, a 401 or 403 is expired, and no answer, a 5xx, a 429 or a 200 without a token is "could not check". The failure memo keeps its reason, so a second check makes no second round trip |
| `test_matchers.py` | Test-output matchers and the v1 stream framing parser; markers split across chunk boundaries must still set the exit code |
| `test_param_types.py` | Every custom click ParamType, valid and invalid, incl. the five on live command paths and `ByteSizeType` (`--erase-size`: decimal, `0x` hex, `K`/`M` suffixes, never zero) |
| `test_supply_value_finite.py` | `lager supply voltage`/`current` value parsing and limit checks refuse `nan` (setpoint, `--ovp`, `--ocp`) and an infinite setpoint, which compare false against every bound; finite and `--`-prefixed negative values still parse |
| `test_safe_unpickle.py` | Deserialization allowlist: refused globals must not be imported as a side effect of refusing them |
| `test_webcam_command.py` | `lager webcam` CLI: the tokenised viewer link on access-gated boxes (`_viewer_url`, the token lookup asking for half a lifetime, the note that promises only how long the link can be opened, its pinned-token and `lager login` variants, and the layout: link on its own line, note under it, hint last), `start --open` opening the printed link (and never the browser without it), and pointing at the link when no browser opens, `start` sending `source`/`started_by`, and `snapshot` writing the decoded JPEG to `--out`. Also the stop hints `start` and `start-all` print, each replayed through the group so the line a user copies stays a command that parses and names the box the way they typed it; `status`, `view` (each option as the field the box takes, clamping shown, excluded pairs named as typed, only a change classed as actuating) and the `snapshot` options, with a box too old for them exiting 9 and saving nothing; `record` writing the decoded video, its options and timeout, the warnings for a recording that stopped at the size limit, was encoded too slowly or whose camera stalled, and a box from before it exiting 9; the CLI's limits pinned to the box's; `status` naming a camera that stopped delivering instead of showing its old rate, and a Mac stream's camera access when it is waiting or denied |
| `test_viewer_link_token.py` | The sign-in token in a viewer link reaches output only on a terminal: `webcam start`/`url`/`start-all` (with and without `--open`), `scope stream start` (text, `LAGER_OUTPUT=json` and a local `--json`) and `scope stream web`, for a stored sign-in, a pinned `LAGER_GATEWAY_TOKEN`, no sign-in and an ungated box, each on a terminal, a pipe, JSON mode and `LAGER_NONINTERACTIVE`. The browser always gets the signed-in link, and a launcher error that echoes the link is redacted |
| `test_read_lock.py` | A read checks the box lock and does not take it: `resolve_box_locked` asks the safety table (with the parsed parameters, so `supply voltage NET` with no value is a read), an actuate call takes the lock, `hold=True` takes it for a long read, another holder refuses a read with exit 6, and an unreachable box still exits 4 |
| `test_json_sweep.py` | Every command in the Click tree against an in-process fake box in JSON mode: one JSON object on stdout or nothing on failure, only error/warning JSON lines on stderr, a lager exit code, and no box lock for a read. Read and actuate run in full (a usage error means the sweep did not reach the command and fails it), admin and interactive on their error path, each net group also lists its nets. `KNOWN_FAILURES` (empty) and `RELIES_ON_BACKSTOP` (empty) can only shrink: a stale entry fails |
| `test_json_tail.py` | The shared JSON-mode mechanisms: the stderr backstop (a plain line becomes the envelope on failure, a warning on success, and is recorded), `run_backend`'s JSON relay of a box script (a number becomes `value`, a failure the envelope, exit 2 stays usage), a plain `click.Abort` as the envelope, a group's subcommands as JSON, and `logs size` naming an unknown box |
| `test_non_object_box_reply.py` | A box reply that is not a JSON object (an array, a string, null) gives a message, not a traceback: the `lager uart` net list, `lager python` and `lager ble-sniffer` download errors (fall back to the body text), `lager binaries list` (exits naming the box) and `remove` (skips the pre-check), the box lock check (skipped, as for an unreadable reply), a null elapsed time from `lager gpi --wait-for`, the lock acquire (200 read as acquired, 409 still exits locked) and release warning (falls back to the body text), the `lager supply` and `lager battery` backends (exit 1), the battery command request (an error naming the box), `lager hello` (an unknown version), and `lager python --detach` (prints the id it minted) |
| `test_uart_json.py` | `lager uart NET --duration N` in JSON mode: the read collected into one object (text, bytes, what stopped it, whether `--until` matched), a held net as the envelope with the take-over command, an unmatched pattern as exit 5, no duplicate envelope |
| `test_scope_stream_json.py` | `lager scope NET stream status`/`stop`/`capture`/`config`/`start` in JSON mode, with the real `scope_stream.py` running in-process as the box against a scripted daemon: one object on success, the error envelope with the box's hint in `fixes` on failure, and a script crash still an envelope (#931) |
| `test_usb_json.py` | `lager usb` in JSON mode and with `--json`: one object per command, the net listing, and the exit code of each failure (not found, not supported, timeout, unreachable, a device that did not return); a command's own `ClickException` is the envelope in JSON mode (#930) |
| `test_box_storage.py` | `box_storage.py` project-level `.lager` merging behavior. Also the per-Box script-execution port: 5000 unless a saved Box with that address records `python_port`, an unusable value or unreadable storage falling back to 5000, and `lager python`'s session building its URL from it `add_box` keeps a port and platform only from the record it replaces (same name, a new address included), never from another Box at the same address |
| `test_macos_local_install.py` | `lager install` / `update` / `uninstall` for a Box on the Mac the CLI runs on: the provisioner's pure pieces (Apple-silicon check, Docker found by path and socket, the launchd job setting the library path immediately before Python, a container with no privileges or devices published on loopback with 8301 for scripts, Rust toolchain choice, the PicoTech header tree, optional steps and optional driver packages reporting a reason instead of failing, config kept unless purged and backed up first), routing (no `--box`/`--ip` go local on macOS only, and loopback addresses only when this Mac holds a local install record; with no record, install/update/uninstall on a loopback Box are refused before any SSH, and `update --check` exits 2; on Linux a bare install or uninstall enters the unchanged SSH path at `127.0.0.1` as the current user, or names the fix when no SSH server answers; Windows gets "not yet supported"), and the saved Box keeping `python_port` while a Box without one is stored exactly as before. No Docker, launchd, sudo or network Also: `--firewall-allow` ignored with a note for the Box on this Mac, a bare `lager uninstall` off a Mac is still an error (even with `--yes` or `--all`), an update leaves out what the install left out, a branch or commit `--version` is refused before Docker is touched, the agent is not replaced when the image download fails, and an uninstall with Docker stopped removes nothing |
| `test_macos_pf_firewall.py` | The pf anchor a remote Mac install puts in front of the Box's published ports when `--firewall-allow` is given: the rendered ruleset (loopback, Docker Desktop's VM network and the listed networks pass, every published port is then blocked, no VPN range built in), strict rejection of anything but a literal address or network and of bad port lists, `--firewall-allow` values checked as CIDR (a bad one is a usage error for install and update, values normalised), the remote apply command run in a shell with stubbed `sudo`/`pfctl` (rules loaded before pf is enabled and before the boot job is written, nothing persisted when the load fails, a distinct status when `/etc/pf.conf` lacks `anchor "com.apple/*"`, a reload that keeps the anchor file on the Mac), the boot job that waits for pf.conf, loads the anchor and enables pf, the removal command (a no-op with no password when nothing is installed), the ports called limited only after the rules applied, install routing (no anchor by default with the open-network warning, the list handed to a remote Mac, `--skip-firewall` with `--firewall-allow` and `--firewall-allow` on a Linux Box both usage errors), `lager update` keeping the firewall state (reloaded when present, never added, left alone when the check fails; `--firewall-allow` writes that list; on a Linux Box a usage error), and uninstall removing the anchor after the Box. No SSH, pf or network |
| `test_macos_remote_install.py` | `lager install` / `update` / `uninstall` when the SSH target is a Mac: detection (only a clean `Darwin` answer to `uname -s` leaves the Linux path; any other answer, an error or a timeout stays on it), the runner that executes on the Mac (copied alone and run with `python -I`, outcome as JSON, errors kept structured, Homebrew added to an SSH session's PATH), copying the installer and a checkout's tracked source, a remote Box published on every interface, the pull retried without the credential store, the saved Box recording `platform` and `python_port` while a Linux Box is stored exactly as before, and routing (install hands a Mac over and keeps any other target on the Linux steps; uninstall and update go by the saved record with no SSH probe). No SSH, Docker, launchd or network Also: a remote update reuses the Mac's recorded `--skip` choices, a checkout is copied to a new directory and older copies pruned only after a successful install, the install stops before copying anything when that Mac needs a password and there is no terminal, and it warns that the Box is open to that Mac's network |
| `test_macos_target.py` | Commands the CLI runs on a Box over SSH, when the Box is a Mac: which Boxes count (loopback on a macOS CLI, or a saved record with `platform: macos`), a loopback Box with no install on this Mac refused before any SSH (shared runner and `lager ssh`), Linux host management refused by name (apt, sysctl, udev, systemd, sudoers, `start_box.sh`, including full-path tools) and never run, ordinary commands not refused, the Box on this Mac run in a local shell with stdin and timeout passed through, a remote Mac and every Linux Box left to SSH with the identical argv, and `lager ssh` becoming a local shell only for the Box on this Mac. No SSH or shell command is run |
| `test_gateway_auth.py` | `gateway_auth.py` bearer-token auth for boxes behind an authenticating gateway, including the pinned CI token (`LAGER_GATEWAY_TOKEN`), and that `check_gateway_status` holds its first-contact retry to the caller's own timeout rather than a fixed 30s -- otherwise a caller with a deadline reports a box that was still answering |
| `test_update_gate.py` | Update rebuild gate: probe parsing, build-hash mismatch, early-exit verdict; the shared `/etc/lager` state-file writer, run against a scratch directory, including that the ref write skips identical content and that the version is recorded only after the container starts; the host CA-certificate step's status and warning; and the `--check` exit-code contract, guarded structurally so no failure ahead of the dry run exits 1 and becomes indistinguishable from "this box needs an update" |
| `test_gateway_callsites.py` | Gateway-auth discovery across every box-talking call site: record the mapping on a discovery 401, retry once with a held token, surface genuine denials, and keep rendering the other boxes' rows |
| `test_host_cli.py` | Host-OS CLI install helpers shared by `lager install` and `lager update`: the reconcile decision table, `--check` labels, exit codes, the probe snippet under a real shell, and the drift guard pinning the deploy scripts' mirror |
| `test_errors.py` | `cli/errors.py` taxonomy, plus main/box_storage/config error paths |
| `test_format_lock_user.py` | `box_storage.format_lock_user` rendering of lock holder identities |
| `test_group_usage.py` | Usage-line formatting for CLI command groups (CommandFirstUsageMixin / LagerGroup) |
| `test_net_group_parse.py` | Net-group argument parsing for all ten `NetGroup` groups: a subcommand first (`lager arm position --box X`, or `lager arm --box X position`) leaves the net name unset for the default-net fallback instead of failing with "No such command '--box'" or listing nets, a net name before the subcommand is kept, and a net named like a subcommand still works |
| `test_power_nonfinite_setpoints.py` | Battery, e-load and solar setpoints refuse `nan` and `inf` before any box request, since every NaN comparison is false and slipped past the range checks |
| `test_install_wheel.py` | install-wheel command: wheel filename to package name parsing |
| `test_uninstall_spec.py` | Pins `lager uninstall`'s removal spec to what `install` / `box-config apply` actually create; lock dissolves when the teardown removes the lock server. `/etc/lager` is kept by default; a `--purge-config` keeps the key registrations, the `no_publish` marker and (on a box with `control_plane.json`) the control plane's files, and runs only after a backup holding the saved nets; `--all` revokes this machine's key only inside lager's managed block, never a loose copy or one another registration still holds Also: an unsaved Mac answering `uname -s` with Darwin takes the Mac steps; Linux, or a failed query, stays on the Linux path |
| `test_update_version_ref.py` | Version reference resolution for git checkouts (semver tags vs. named branches) |
| `test_bench_export.py` | `lager bench export`: fetches `GET /bench` on :9000 and prints the manifest with sorted keys (or one line with `--compact`, or to a file with `--out` plus a one-line summary on stderr); a 404 is an update prompt naming 0.50.0, other HTTP errors show the status and body, a connection failure points at `lager hello`, and a reply that is not a manifest is refused and never written |
| `test_nets_describe_fields.py` | `lager nets describe --dut-connection` / `--test-hint` / `--clear-test-hints`: the two control-plane fields are merged onto the saved record next to purpose, notes and tags, duplicate hints collapse, side-car fields survive, and the nothing-given message names the new options |
| `test_nets_channel_less_roles.py` | Roles with no channel, spelled as an empty channel list: a `scope` net is saved without a pin, because a pin is what tells the box an old record is a channel |
| `test_update_scope_daemon.py` | Every box carries a scope daemon built from the Rust it runs: `start_box.sh` builds it on install, update and config apply, and rebuilds it when the daemon sources or the installed PicoTech headers change. Any one family's headers are enough to build, so a box with only `libps2000` gets a daemon. `start_box.sh`, `lager update` and the deploy script agree on which headers count, and a box with none and a PicoScope attached is told which package to install. `lager update` installs the SDK on every box with no headers unless `--skip-picoscope`: each sudo in its repo setup is a grant `lager install` writes, its apt-get matches the SETENV grant, the repo is the one install adds, the packages install over `sudo -n` only, and a missing repo or a failed install warns with the command to run instead of failing the update |
| `test_scope_bench_commands.py` | `lager scope` status, trigger readback, holdoff, acquire, roll, fft and display: each command line is one action on the box's warm handler with its parameters, a value out of range is refused before the box, and a PicoScope edge trigger sends only the settings named while a Rigol keeps the script path. Also `stream start` and `stream web` output: the link on its own line, the gated note under it, a stop hint that replays as a command, and `stream web` pointing at the link when no browser opens |
| `test_scope_impl_daemon_errors.py` | The scope impl script reads a daemon refusal as a failure: `{"Response": {"response": "Error"}}` comes back as an error, where a trigger level beyond the range used to print that it had been applied |

#### Measurement Unit Tests (`test/unit/measurement/` -- 4 files)

| File | What it tests |
|------|---------------|
| `test_joulescope_cache.py` | JS220 close-vs-instance-cache coherence; the warm `/net/command` path bug |
| `test_joulescope_serial.py` | JS220 location parsing and serial-number device matching on the warm path |
| `test_ppk2_unit.py` | PPK2 pure logic: location parsing, dispatcher routing, singleton caching, read math |
| `test_watt_reads.py` | Watt-meter current/voltage/all reads, the shared SI formatter, and the averaging window |

#### BluFi Unit Tests (`test/unit/blufi/` -- 3 files)

| File | What it tests |
|------|---------------|
| `test_blufi_notification_framing.py` | `BlufiClient` receive framing: the one-byte read sequence wrapping after 255 with no false mismatch, a real gap still logged, and a frame that fails its checksum dropping its whole message so no truncated message or stale prefix reaches the parsers |
| `test_blufi_unit.py` | BluFi protocol parsing (696-line pytest suite) |
| `test_blufi_scan.py` | `BlufiClient.scan()` BLE advertisement presence checks |

#### Tools Unit Tests (`test/unit/tools/` -- 21 files)

These tests cover the scripts in `tools/`. The `unit (root)` job runs them.

| File | What it tests |
|------|---------------|
| `test_assert_hello_version.py` | `tools/assert_hello_version.sh` against a fake `lager`: the expected release passes, another version, a version that only starts the same, `Unknown`, and a box that does not answer fail, and a ref check passes only on the named commit or `(release)`, with a coloured ref read through its escape codes. Also that every "Verify box healthy" step in `update-regression.yml` runs it rather than a bare `lager hello` |
| `test_bench_alert.py` | `tools/bench_alert.sh alert` against a fake `gh`: with several open alert issues, the one listed first gets the comment and the script exits 0, even when gh writes the later issue numbers after a pause (a `| head -1` there died of SIGPIPE under `pipefail` and filed nothing); one open issue gets the comment; and a failed issue list still stops the alert instead of filing a new issue |
| `test_bench_release_lock.py` | `tools/bench_release_lock.sh` against a fake `lager`: no lock means no unlock; a lock held by a run of this repository is released and the release confirmed, including an unlock on the last attempt, whose confirming probe treats another holder's lock as a notice and a box that stops answering as an unconfirmed release; a box that does not answer is asked again; a box that never answers, or a lock that survives the unlock, is a `::warning` naming the holder and the unlock command, never a failed step; another holder's lock, or any lock outside GitHub Actions, is never forced; and the probe asks under a holder other than the run's own, because the fake `hello`, like the real one, says nothing about the caller's own lock (#661). Also that no workflow releases a lock with the silent `2>/dev/null || true` form that hid one in #639 |
| `test_bench_schedule_check.py` | `tools/bench_schedule_check.py`: the nightly cadence signals kept distinct -- a missed night (gap), a dead cron (stale), and a schedule drifting later (lateness vs the cron parsed from `nightly-bench.yml`), which spacing alone cannot see. Also that only the newest interval raises a gap, so a missed night stops alarming once the next scheduled night runs, and that a stale scheduled-only answer is replaced by the fresh scheduled runs the all-events query shows -- never merged into a fake gap -- while a genuinely dead cron still alarms |
| `test_bench_workflow_health.py` | `tools/bench_schedule_check.py`'s checks across every `Bench:` workflow: one that is disabled or unknown to GitHub is a problem, Bench: Extended with no scheduled run in 8 days is a problem, and Extended's problems are written to their own file for the `bench-alert-extended` issue, never to the nightly's `bench-alert` |
| `test_bench_suite_gate.py` | `tools/bench_suite_gate.sh` on real summary shapes: without a skip budget it still passes a run with skips but its notice names them ("all 71 checks pass" with six skipped is how a section went unnoticed); with one, a run over budget fails, a summary with no skip column counts as zero skips, a non-numeric budget and a budget on the deployment format are refused, and a missing summary still fails first. Also that every harness gate call in a workflow passes a skip budget set in its own step |
| `test_bench_watchdog_env.py` | Pins `bench-watchdog.yml`'s `env:` block against the names `tools/bench_schedule_check.py` reads: the workflow must set no threshold at all (a second copy is how the gap threshold came to override 36 with 26 and alarm on a late night), and every threshold the tool reads must carry a default |
| `test_box_api_surface.py` | `tools/box_api_surface.py`, which the `Release: lager-rs API check` workflow runs on each release tag: each way the box registers a route, an action (`==`, `!=`, `in`, a module table, `TABLE[action]`, `TABLE.get(action)`, a helper handed `action`, a helper handed the request body that reads `action` from it with `.get("action")` or `["action"]` under any name), a Socket.IO event, a debug service path or feature, and a `/status` capability is extracted; files under a `tests` directory are not; this checkout's known surface (`/net/command` roles, debug features, capabilities, `/ble/command` and `/blufi/command` actions) is still found, so a box refactor cannot blind the check; the diff names each kind of addition and removal, says what it cannot see, and is empty when nothing changed |
| `test_changelog_fragments.py` | `tools/changelog_fragments.py`: `--check` refuses a fragment with a bad name or type, an empty one, one that is not a bullet, one with a heading or a conflict marker, and an entry written into the Unreleased section of `CHANGELOG.md`, and the shipped tree passes; `--assemble` writes the sections in Keep a Changelog order below the still-empty Unreleased section, deletes the fragments, and refuses no fragments, an existing version, a bad version (including one with a trailing newline), a `--date` that is not a real YYYY-MM-DD date, or a failing check without changing the file; `--preview` writes nothing |
| `test_check_docs_flags.py` | `tools/check_docs.py`'s flags check: an option table row or options bullet is read whichever spelling comes first, so a stale long flag on a `-i` / `--interactive` row is reported, while prose and fenced examples are not read |
| `test_check_docs_notes.py` | `tools/check_docs.py --only notes` against a scratch docs tree: a release-notes page not named vX.Y.Z (a pre-release or an index page) is reported as a finding instead of ending the check with a traceback, and a matching tree passes |
| `test_check_imports.py` | `tools/check_imports.py` against a throwaway package: a subpackage whose `__init__` raises something other than `ImportError` is recorded as an import failure and reconciled against the baseline (covered: passes; not covered: fails naming it) instead of ending the check with a traceback |
| `test_check_linux_impact.py` | `tools/check_linux_impact.py` against a scratch git repository: a modified or deleted `box/` file needs a ledger entry, including one whose name git quotes (a non-ASCII byte), a file outside `box/` and `cli/` does not, and a new file does not; the ledger parser reports a line with a missing or empty field, an unknown risk, or a path listed twice |
| `test_check_ste.py` | `tools/check_ste.py --update-baseline`: refused with `--only` or `--path`, which used to rewrite the baseline from the filtered scan and drop every other budget, leaving the file unchanged; without a filter it rewrites the baseline from the whole tree and the gate then passes; the sentence splitter masks `vs.`, `St.` and the other abbreviations only as whole words, not at the end of `devs.`, and the list-marker strip removes `1)` as well as `1.`; a page's procedural cap follows its path inside the repository, not a `getting-started` directory above the checkout |
| `test_check_translations.py` | `tools/check_translations.py --reflow`: a line break between two CJK characters is joined, a single trailing space before the break is dropped rather than kept as the same stray gap, and a two-space hard break is left alone; `--record` on an English page with no translation exits 1 instead of reporting it as recorded |
| `test_coverage_checker.py` | `tools/check_coverage_counts.py`: platform-gated rows are not drift (and `--fix` must not rewrite them), the anchored summary parse `FORCE_COLOR` defeated, and a missing `pytest-timeout` reported as the missing plugin rather than as a failing suite. Also the modes: with no flag it checks only the inventory rows and runs no suite, so stale run counts and headers pass; `--files-only` still checks the headers; `--counts` catches and `--fix` rewrites the run counts. Also `tools/check_docs.py`'s `.mintignore` matching: anchored rules stay in the docs root, and a slash in the middle of a rule anchors it as gitignore does |
| `test_coverage_fix_sections.py` | `tools/check_coverage_counts.py --fix`: a row stale in one inventory table is removed from that table only, so a file moved between suites keeps its row in the table where it now lives |
| `test_deployment_run_test.py` | `test/integration/infrastructure/deployment.sh`'s own `run_test` and `ble_scan_summary`, pulled out of the script and driven with stub commands: a command that fails once and then succeeds is reported `[FAIL]` with the failed run's output, runs exactly once, and is never counted as a pass (#792); a pass prints nothing and an expected failure still passes; and a BLE scan, failed or passed, shows its device count, error line and exit status but never an advertiser's name or address |
| `test_gen_agent_commands.py` | `tools/gen_agent_commands.py`: the agent command reference is deterministic and the bundled copy is current, every command line carries a safety class, an unclassified command and a table entry for a command that is gone both fail, `--check` fails on a stale file, and a command classified twice is refused |
| `test_pdf_pages.py` | `tools/pdf_pages.py`: PNG and text extraction (skips without pymupdf, which is AGPL) |
| `test_run_pip_audit.py` | `tools/run_pip_audit.sh` against a fake `pip-audit`: every ID in the ignore file becomes an `--ignore-vuln`, comments and blank lines are dropped, an empty file passes none, and an ID on a last line with no trailing newline is still passed |

#### Root Unit Tests (`test/unit/test_*.py` -- 14 files)

| File | What it tests |
|------|---------------|
| `test_bench_chain_trigger.py` | `nightly-bench.yml` holds its own `bench-chain-*` concurrency group for the whole run, different from the children's `hardware-ci-*` group; only the chain triggers on push to `main`, never a leaf; its docs-only filter never skips a change under `cli/`, `box/`, `tools/`, `test/` or the workflows; the failure alert links the commits since the last green run |
| `test_bench_stale_lock_release.py` | Every bench workflow starts by releasing a box lock left by a dead run of this repository, before its connectivity check, in one byte-identical step; run against a stand-in `lager`, the step releases a lock held by a run of this repo and leaves a person's lock, another repo's CI lock, an unlocked box and an unreachable box alone |
| `test_bench_cleanup_timeouts.py` | Tree-wide guard: every `if: always()` step on a `self-hosted` bench job carries `timeout-minutes` and `continue-on-error`, and the bench jobs are still serialized on one non-cancelling concurrency group |
| `test_bench_power_on_action.py` | The three bench workflows power the instruments on through ONE composite action, `bench-power-on`, where each used to carry its own copy of the script. Every caller `uses` it with no `run:` of its own, passes the same five inputs from the same expressions, and sets exactly its own keys (`bench-extended.yml` keeps `id`, `if` and `continue-on-error`; the other two have none). The action is composite, takes every input through `env:` and expands none inside `run:`, reads no variable it is not given, and still gates the Keithley 2281S on `KEITHLEY_PRESENT`. No workflow drives the relays itself, and zizmor is given the actions directory as well as the workflows |
| `test_nightly_notify_scope.py` | Every workflow job that can write an issue runs only for the scheduled run or a run of `main`, so a branch dispatch cannot file or close an alert that describes main: both notify jobs of `nightly-bench.yml`, and the notify job of `bench-extended.yml`. ALL workflows are scanned, and an issue-writing job must be in that table or in a second one with a written reason (the schedule watchdog is). Each job's existing condition is pinned too, since the clause is ANDed onto it |
| `test_coverage_report_step.py` | `static-checks.yml`'s coverage "Report" step, run as GitHub runs it against a stand-in `python` printing an ascending `coverage report`: the summary keeps the lowest-covered modules, the header and the TOTAL line, and still caps the list, which `tail -40` used to cut from the wrong end |
| `test_lager_rs_issue_step.py` | `lager-rs-api-check.yml`'s "Open a lager-rs issue" step, run as GitHub runs it with a stub `gh`: an existing issue with the same title is not duplicated, no match or a different title creates one, and a failed `gh issue list` fails the step instead of reading as "no issue" and opening a duplicate |
| `test_workflows_readme_table.py` | `.github/workflows/README.md` has a row for every workflow file, no row for a file that does not exist, and each row's sidebar name equals that workflow's `name:` |
| `test_packaging_agent_guide_step.py` | `packaging.yml`'s agent guide step, run as GitHub runs it against a stand-in `lager`: it passes when every listed topic prints, and fails when a topic is empty, when `lager agent guide --list` fails, or when the list is empty. `release-validation.yml` must run the same agent guide step and the same LICENSE and NOTICE check |
| `test_no_global_os_path_patches.py` | Tree-wide guard: no test may patch `os.path` (process-global; on Python >= 3.14 it also rewrites every `pathlib.Path.exists()`) — patch the module's seam or use a real temp path |
| `test_update_check_dry_run.py` | `update-regression.yml`'s "Update dry run (--check)" step, run as GitHub runs it (`bash -eo pipefail`) against a stand-in `lager`: an unchanged box passes, and a moved version, a box that stops answering after the check, and a hello with no `Version:` line each fail with the step's own `::error` annotation |
| `test_upstream_attribution.py` | Code derived from upstream projects keeps their notices: `cli/simple_hdlc.py` and every file under `box/lager/blufi/` (globbed, so a new file must carry it) name the upstream copyright and SPDX expression; `NOTICE` carries the full simple-hdlc and EspBlufiForAndroid license texts; `cli/NOTICE` (shipped in the wheel) has the same simple-hdlc entry as the root; `cli/MANIFEST.in` includes it |
| `test_rust_checks_detect_step.py` | `rust-checks.yml`'s "Detect rust changes" step, run as GitHub runs it in a scratch git repository: a pull request with no change under `box/oscilloscope-daemon/` skips the cargo steps, while a change there or to the workflow runs them, including a change whose path list is longer than the pipe buffer, which a `grep -q` pipeline under pipefail used to report as no change |
| `test_supply_settle.py` | The DP821 suite's `_wait_for_regulation`: replays the captured 0.17 A enable transient to pin that agreeing reads inside a plateau are not a settle, that a genuine steady load settles at once and is left for the caller to judge, and that a wired channel names its fixture on failure |

### MCP Tests (`test/mcp/`)

#### Unit Tests (`test/mcp/unit/` -- 17 files)

| File | What it tests |
|------|---------------|
| `test_tool_registration.py` | MCP server registers exactly the expected discovery/planning tools |
| `test_api_reference.py` | `api_reference` driver introspection: the class named in `_DRIVER_CLASSES` must be the user-facing one an agent's `lager python` script actually calls |
| `test_arm_reference.py` | The robot-arm reference an agent drives a Dexarm from (there are no arm MCP tools): the `arm` role resolves to it, it is introspected from `Dexarm`, it advertises `get_acceleration` and the optional retract, and its gotchas warn off M889 and `disable_motor()` |
| `test_bench_loader.py` | Bench loader: raw net descriptors to typed network objects |
| `test_box_tools.py` | box_manage MCP tool: health checks and reload operations |
| `test_capability_graph.py` | Capability graph builder from bench resources |
| `test_control_tools.py` | `lager.mcp.tools.control`: scoped box-control tools gated by `LAGER_MCP_ALLOW_CONTROL` |
| `test_dut_context.py` | DUT context: schema types, net metadata, DUT slot parsing, context-aware tools |
| `test_exec_tools.py` | `lager.mcp.tools.exec`: box_exec/read_file/write_file/list_dir, gated by `LAGER_MCP_ALLOW_EXEC` |
| `test_heuristic_engine.py` | Heuristic engine: requirement inference and suitability assessment |
| `test_schemas.py` | MCP schema model validation (BenchDefinition, NetDescriptor, CapabilityGraph) |
| `test_server_state_reload.py` | MCP server state: auto-reload when bench.json or saved_nets.json change (including a watched file that appears after startup), injected state never reloads, the bench and graph are published as one object so racing readers of `get_bench_and_graph` never see a torn pair while two separate reads can, `reload_bench` takes the reload lock, a file-backed bench carries the live instruments on a copy while an injected one never scans, and `ensure_loaded` loads from disk once |
| `test_bearer_auth.py` | `lager.mcp.auth`, the optional bearer token on the MCP port, driven as a raw ASGI callable: no token file changes nothing; a token file the server cannot use (empty, unreadable, a directory) refuses every request with 503 and never opens the port; a refused request never reaches the app; `enable`, `rotate` and `disable` take effect on the same instance with no restart; and neither the token nor a presented value reaches a log |
| `test_server_app.py` | `lager.mcp.server.build_app` puts the bearer check in the request path of the BUILT app, each app runs the session manager its own route uses (the SDK makes a new one per build), and the startup posture lines warn when a control or exec tier is on with no token |
| `test_net_types.py` | The one net-type table (`engine.net_types`): every `NetType` member has a row and every row's role resolves through `NetType.from_role` (the no-enum allowlist stays honest), every `reference` names an `API_REFERENCE` entry and the rows without one are exactly the documented exceptions, role and alias lookups resolve while an enum name is never aliased (`PowerSupply2Q` stays unanswered), and the bench loader, the capability graph and the planner's phase all read the same row |
| `test_bench_manifest.py` | The bench manifest and what feeds it: `schema_version`, `box_id` and a content hash that ignores `generated_at`, changes with the bench and survives a JSON round trip; `capability_bindings` filled from the graph on a copy (the shared bench is never mutated); `reference_keys` per net; `metadata_sources` naming `bench.json` or `saved_net` per field, a malformed override not credited; the HTTP loader gone; scanner records flattened to descriptors; the instrument cache scanning once per TTL, remembering a failed scan for the TTL, sharing one scan across concurrent callers and handing out copies; and `get_test_example` returning per-type snippets plus a repository link with no file dependency |
| `test_test_patterns.py` | The agent-facing test-pattern catalog names only real `NetType` members, so a script an agent generates cannot fail on an enum member that does not exist |

#### Integration Tests (`test/mcp/integration/` -- 1 file)

| File | What it tests |
|------|---------------|
| `test_agent_loop.py` | End-to-end agent workflow on an in-process bench (no box): discovery, suitability, `lager python` execution, verify. Run by `mcp-extra`. |

### Python API Tests (`test/api/` -- 88 files)

These are **standalone scripts, not pytest** (see `test/CONVENTIONS.md`): each defines `main()`
and runs on a box via `lager python`. None of them run in the PR gate.

#### Power (5 files)

| File | What it tests |
|------|---------------|
| `test_supply_Rigol_DP821.py` | Live measurements, output mode, voltage sweep, stability, OVP/OCP state, rapid cycling, a negative voltage refused, a repeated disable |
| `test_supply_Keithley_2281S.py` | Setpoint vs. measured accuracy, power consistency, protection limits, monitor state |
| `test_battery_Keithley_2281S.py` | Battery simulator: mode entry, SOC/VOC/capacity/ESR, terminal voltage, protection lifecycle, a negative SOC and an unknown mode refused |
| `test_eload_comprehensive.py` | CC, CV, CR, CP modes, enable/disable, state verification |
| `test_solar_comprehensive.py` | Set, stop, irradiance, resistance, temperature, VOC, MPP |

#### Communication (31 files)

- I2C, across three backends: `test_i2c_aardvark.py`, `test_i2c_aardvark_api.py`,
  `test_i2c_labjack.py`, `test_i2c_labjack_api.py`, `test_i2c_ft232h.py`.
- SPI, across three backends and both CS modes: 13 files, including
  `test_spi_dead_zone_clamp.py` and `test_spi_write_readback.py`.
- UART: `test_uart_comprehensive.py`, nightly against the CI peer: opening, settings, the exclusive open, and `PING`/`ID?`/`ECHO`/`COUNT?` round trips. Hardware flow control is never turned on (RTS/DTR drive the peer's reset).
- BLE: 4 files.
- BluFi: `test_blufi_comprehensive.py`.
- WiFi: `test_wifi_comprehensive.py`, `test_wifi_new_methods.py`.
- J-Link: `test_debug_comprehensive.py`.
- GPI level wait: `test_wait_for_level.py`, 15 sub-tests.

#### I/O (18 files)

- ADC: `test_adc_multiple.py`, `test_adc_continuous.py`.
- DAC: `test_dac_output.py`, `test_dac_ramp.py`, `test_dac_adc_loopback.py`.
- GPIO: `test_gpio_output.py`, `test_gpio_input.py`, `test_gpio_multiple.py`,
  `test_gpio_pulse.py`, `test_gpio_ft232h.py`, `test_gpio_ft232h_api.py`,
  `test_gpio_aardvark_api.py`.
- `test_pin_conflict.py` runs nightly: an `i2c1` scan claims FIO4/FIO5, `gpio20` (FIO4) must warn and `gpio18` must not.
- Also `test_io_comprehensive.py`, `test_pwm_measurement.py`,
  `test_LabJack_T7.py` (11-group suite), and `test_usb202.py` (MCC USB-202 DAQ).
- `test_LabJack_U3.py` (LabJack UD-series over the Exodriver). It needs no box and
  no saved nets. It drives the U3 directly, so it also runs standalone on any
  machine with the device attached. Checks written from LabJackPython's source
  rather than observed behavior are labelled INFERRED.

#### Sensors (9 files)

Thermocouple (single, multiple, monitor), watt profile, multi-sensor lifecycle, energy analysis
and statistics, `test_joulescope.py` (254 assertions), and `test_ppk2.py`.

#### Measurement (1 file)

`test_scope_picoscope.py` drives a real PicoScope through `lager python`. It checks that the SDK
opens and reports a model and channel count, and that settings survive a round trip through the
hardware. The measurements must agree with each other, so the suite passes on an open probe.

#### Peripherals (9 files)

Scope (basic, measurements, multichannel, scales, trigger), robotic arm, webcam, rotation encoder,
linear actuator.

#### USB (8 files)

`test_Acroname.py` plus enable/disable, multi-port, net API, power-cycle timing, stress, and
toggle tests.

#### Security (1 file)

`test_hsm.py` runs one key through generate, public key, sign (verified with `cryptography`) and
delete on a scratch object ID, and refuses a wrong password. `LAGER_HSM_ALLOW_RESET=1` adds a reset.

#### Utility (4 files)

`test_custom_binaries.py` (binary listing, not-found handling) and `test_list_nets.py`.
`test_box_info.py` reads what the box reports about itself, from inside the box. It checks
`/hello`, the `/status` version and commit, the saved nets three ways, and the lock it
runs under. `test_nets_lifecycle.py` takes a `ci_scratch_*` uart net on
`/dev/null` through add, rename, describe and delete, and checks every other net is unchanged.

### Bash Integration Tests (`test/integration/` -- 42 files)

Run from the host against a real box. `static-checks` runs `bash -n` and `shellcheck` over all of
them; only the eighteen listed under "What CI does NOT run" execute.

| Directory | Files | Contents |
|---|---:|---|
| `communication/` | 16 | `i2c*.sh` (4 backends), `spi*.sh` (6), `uart.sh`, `wifi.sh`, `debug.sh`, `jlink_script.sh`, `radios.sh` |
| `infrastructure/` | 8 | `generic.sh`, `boxes_config.sh`, `box_config.sh`, `nets.sh`, `deployment.sh`, `devenv.sh`, `python.sh`, `box_ops.sh` |
| `power/` | 6 | `supply.sh`, `battery.sh`, `solar.sh`, `eload.sh`, `keysight_supply.sh`, `multichannel_supply.sh` |
| `io/` | 5 | `labjack.sh`, `usb202.sh`, `gpio_aardvark.sh`, `gpio_aardvark_loopback.sh`, `gpio_ft232h.sh` |
| `usb/` | 3 | `usb.sh`, `ykush.sh`, `acroname.sh` |
| `measurement/` | 1 | `logic.sh` |
| `sensors/` | 1 | `thermocouple.sh` |
| `security/` | 1 | `hsm.sh` |
| `peripherals/` | 1 | `arm.sh` |

### Test Framework (`test/framework/`)

| File | What it provides |
|------|------------------|
| `harness.sh` | Bash test framework: `init_harness`, `track_test`, `print_summary` |
| `colors.sh` | Terminal color utilities for test output |
| `fixtures.py` | Reusable pytest fixtures with hardware auto-cleanup |
| `test_utils.py` | Python helpers: cache, connectivity, formatting |

## How to Run

### Unit tests (no hardware)

Run each suite as its own pytest invocation, exactly as CI does. `PYTHONPATH` must include the
repo root and `box/`. `--import-mode=importlib` keeps same-named modules in different suites from
a collision, and `-c /dev/null` stops `test/mcp` from shadowing the `mcp` PyPI package.

```bash
export PYTHONPATH="$PWD:$PWD/box"
PYTEST="pytest -v --import-mode=importlib -c /dev/null --timeout=60"

$PYTEST test/unit/cli/
$PYTEST test/unit/box/
$PYTEST test/unit/measurement/
$PYTEST test/unit/blufi/
$PYTEST test/mcp/unit/
$PYTEST test/unit/test_*.py test/unit/tools/
```

Do **not** run `pytest test/unit/` as a single command: `test/unit/box/` and
`test/unit/measurement/` install incompatible `lager` packages into `sys.modules` and cannot share
a process. Running them together fails with a message from `test/unit/box/conftest.py` saying so.

Dependencies: `pip install -e cli/` plus `pip install -r test/requirements-unit.txt`.

That file's ten entries carry major-version caps so an upstream major cannot turn a required
context red with no change in this repo. The **floors stay deliberately low**, because the same
file feeds the compat matrix and pip resolves differently per interpreter. `numpy` lands on
2.2.6 for 3.10, but on 2.4.6 for 3.11 and 2.5.1 for 3.12. A floor pinned to whatever 3.11
resolved will break `compat (py3.10)`. Verify any floor change against the oldest version in the
matrix:

```bash
pip install --dry-run --ignore-installed --only-binary=:all: \
    --python-version 3.10 --target /tmp/x -r test/requirements-unit.txt
```

### Hardware suites

```bash
# Python API tests (on real hardware, via the box)
lager python test/api/power/test_supply_Rigol_DP821.py --box <YOUR-BOX>

# Bash integration tests (from host)
./test/integration/power/supply.sh <BOX> <NET>

# MCP integration tests (no box needed; CI runs them in `mcp-extra`)
PYTHONPATH=.:box pytest test/mcp/integration/ -v --import-mode=importlib -c /dev/null
```

<!-- Copyright 2024-2026 Lager Data -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
