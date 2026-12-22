# Lager Run Record

**Version: 1** · Status: draft · Last updated: 2026-10-13

This document specifies the **Run Record**: one JSON document per
`lager python` invocation that describes what ran, on which box, in what
state, and what came out.

The schema, [`run-record.v1.schema.json`](run-record.v1.schema.json), is
normative for structure: which fields exist, their types, and which are
required. This document is normative for meaning: where each value comes
from and how it is computed. A test (`test/unit/box/test_run_record_schema.py`)
checks that the example validates, that records the box produces validate, and
that every field in the schema is described here.

Lager produces the record with or without a control plane. Anything that
wants stronger guarantees, such as verified identity, signatures, or an
append-only archive, collects the record from the box (§8) and wraps it. A
wrapper MUST NOT change the record it wraps.

The key words MUST, MUST NOT, SHOULD, and MAY are used as in RFC 2119.

---

## 1. Observers

Each field has one observer: the only party that can state the value
truthfully.

| Observer | Fields | Trust |
| --- | --- | --- |
| **Box** | Everything except the two sections below. The box receives the code, runs the process, emits the output, sees the exit, and holds the output files. | Observed. |
| **Client** | `clientAsserted`. The command line, where the code sits in its Git repository, labels. | Recorded, not verified. |
| **Script** | `scriptAsserted`. Facts only the running test knows, such as the firmware on the device under test. | Recorded, not verified. |

A consumer SHOULD trust box-observed fields over asserted ones. When they
disagree (for example `clientAsserted.files` vs `code.files`), the record is
still valid. The disagreement is itself evidence.

## 2. Identity

- `runId` is the `LAGER_PROCESS_ID` the client mints for the run, a UUID. If
  the client sends none, or one that is already recorded, the box mints one.
- `box.boxId` identifies the box's record store. The box mints it, a UUID,
  the first time it records a run, and keeps it in
  `/etc/lager/run_records/box_uid`. It is never `unknown`. It survives Lager
  updates and container rebuilds. It does not survive losing that directory,
  as an OS re-image does; the box then mints a new `boxId` and `boxSequence`
  starts again at 1.
- `box.hardwareId` is `mac:<address>`: the lowest MAC address among the
  host's physical network interfaces (virtual interfaces such as bridges and
  `docker0` are excluded). It survives re-imaging, so it links a box's old
  and new `boxId`. It is null when no physical interface is visible.
- `boxSequence` starts at 1 and increments by one for every run the box
  accepts, including runs that fail to start. It is scoped to `boxId`. A gap
  in `boxSequence` means a record is missing.
- `recordHash` is not a field. It is computed as `sha256(JCS(record))`,
  lowercase hex, where JCS is RFC 8785 (JSON Canonicalization Scheme).

## 3. Time

Every timestamp in the record comes from the box's clock. Lab boxes often
have no time synchronization, so the record states whether the clock was
synchronized (`boxState.clock`). A consumer that judges staleness or ordering
from timestamps MUST take `boxState.clock.synced` into account. A control
plane that receives the record SHOULD record its own receipt time, and that
time is authoritative when the two disagree.

All timestamps are UTC, RFC 3339, with exactly six fractional digits and a `Z`
suffix: `2026-10-07T18:04:11.123456Z`.

## 4. Lifecycle

1. **Open.** When the box accepts a `/python` request, it assigns
   `boxSequence` and records `startedAt`, `box`, `boxState`, `code`,
   `environmentPassed` and `clientAsserted`. A request with nothing to run is
   rejected before this point and is not recorded.
2. **Final.** When the process ends, the box sets `finishedAt`, `exit`,
   `outputs`, `log` and `scriptAsserted`, and stores the record (§8). A final
   record never changes again.
3. **Lost.** When the box's execution service starts, it finalizes every run
   still open, which happens only after a restart mid-run, with
   `exit.reason = "lost"`. A restart therefore never leaves a gap in
   `boxSequence`.

## 5. Recording policy

A box records in one of two modes, set in `/etc/lager/run_records/policy.json`
as `{"mode": "local"}` or `{"mode": "collected"}`. With no file, the mode is
`local`. The same file may hold `"keep": N`, how many final records (and run
output folders) the box keeps: a whole number from 10 to 100000, default 500.

| | `local` | `collected` |
| --- | --- | --- |
| Use | A plain box with nothing collecting records. | A box whose records a consumer collects (§8). |
| Records kept | The most recent `keep` (default 500). | All of them, until the consumer collects them. Never pruned. |
| Log and output bytes | Not retained. Hashes only. | Retained up to the cap in `retention.maxBlobBytes`. |
| Cannot write a record | The run goes ahead unrecorded, and the box logs it. | **The box refuses the run** with HTTP 503. |

In `collected` mode the box MUST NOT start a run it cannot record. For an
evidence system an unrecorded run is worse than a refused one. "Cannot
record" includes a disk with less free space than two full-size blobs plus
16 MiB. A run whose record fails to finalize after it started is the one case
the box cannot refuse; it shows as a gap in `boxSequence`.

## 6. Fields

All hashes are SHA-256, lowercase hex.

| Field | Meaning |
| --- | --- |
| `schema` | Always `"lager.run-record/v1"`. |
| `runId` | §2. |
| `boxSequence` | §2. |
| `state` | Always `"final"`. Only final records leave the box. |
| `startedAt` | When the box accepted the run. |
| `finishedAt` | When the run ended. Null for `lost`. |
| `box` | §6.1. |
| `boxState` | §6.2. |
| `code` | §6.3. |
| `environmentPassed` | Names of the variables the client forwarded with `--passenv`, sorted. **Names only, never values.** |
| `exit` | §6.4. |
| `outputs` | §6.5. |
| `log` | §6.6. |
| `retention` | §6.7. |
| `clientAsserted` | §6.8. Null when the client sent nothing. |
| `scriptAsserted` | §6.9. Null when the script asserted nothing. |
| `safeState` | §6.10. Optional: absent unless some saved net declares a `safe_state`. |
| `dutState` | §6.11. Optional: absent in records from older boxes. |
| `results` | §6.12. Optional (v1.1): absent unless the run reported results through `lager.testing`. |
| `resultsSummary` | §6.12. Present exactly when `results` is. |
| `identity` | §6.13. Optional (v1.2): absent in records from older boxes. |

### 6.1 `box`

| Field | Meaning |
| --- | --- |
| `boxId` | §2. |
| `boxName` | A human name for the box: `/etc/lager/box_id` if present, else the hostname. Informational; not an identity. |
| `hostname` | The host's hostname. |
| `hardwareId` | §2. |

### 6.2 `boxState`

Captured when the box accepts the run, before any user code runs.

| Field | Source |
| --- | --- |
| `lagerVersion` | First field of `/etc/lager/version` (`box_version\|cli_version`). |
| `deployedByCliVersion` | Second field of `/etc/lager/version`. |
| `ref` | Content of `/etc/lager/ref` (`<ref>@<sha>`), or null. |
| `os` | From the host's `/etc/os-release`: `prettyName` is `PRETTY_NAME`, `id` is `ID`, `versionId` is `VERSION_ID`. Null when the file is not visible. |
| `kernel` | The running kernel release (`uname -r`). |
| `clock` | From the kernel's clock discipline (adjtimex(2)): `synced` is the signal `timedatectl` reports as "System clock synchronized", and `maxErrorMicroseconds` is the kernel's estimate of the maximum error. Both null when the box cannot read them. |
| `nets` | The parsed content of `/etc/lager/saved_nets.json`, verbatim, or `[]`. |
| `netsHash` | `sha256(JCS(nets))`. Two runs with the same `netsHash` ran against the same net configuration. |
| `instruments` | §6.2.1. |

#### 6.2.1 `boxState.instruments`

The physical units behind the nets, so a consumer can look up a unit's
calibration and maintenance history by serial number. One entry per distinct
instrument and address in `nets`, sorted by `connection`. Read from the
addresses the nets are saved with. The box sends no command to an instrument
to fill this in.

| Field | Meaning |
| --- | --- |
| `type` | The instrument type, as the net names it (e.g. `Keithley_2281S`). |
| `connection` | The address the box uses: VISA resource, `serial://` resource, or device path. |
| `serialNumber` | The unit's serial number, or null when the address carries none. |
| `serialSource` | Where `serialNumber` came from (below), or null. |
| `firmwareVersion` | The instrument's firmware version. Always null in this version (§6.2.2). |
| `nets` | Names of the nets that use this instrument, sorted. |

| `serialSource` | Meaning |
| --- | --- |
| `usb-device` | The USB serial number of the instrument itself, from its VISA address. For USB-TMC instruments this is the instrument's own serial number, and the box can only open the unit it names. |
| `usb-adapter` | The USB serial number of a cable or adapter between the box and the instrument (for example a USB-to-RS-232 cable). It identifies the cable, not the instrument. |
| `idn` | Reserved for the serial number an instrument reports in its `*IDN?` response. |

A consumer MUST NOT treat a `usb-adapter` serial number as the instrument's.

#### 6.2.2 Reserved for a later version

Reading `firmwareVersion` and an `idn` serial number requires sending
`*IDN?` to each instrument as a run starts, which can stall on a busy
instrument. This version does not do it.

### 6.3 `code`

What the box received, hashed by the box.

| Field | Meaning |
| --- | --- |
| `kind` | `"script"` (a single file) or `"module"` (a zip). |
| `archiveSha256` | For `module`, the hash of the zip as received. Null for `script`. |
| `files` | One entry per file, `{path, size, sha256}`, sorted by `path`. For `script`, one entry. For `module`, every regular file in the zip, including files added with `--add-file` and `.lager` includes. `path` is the path inside the upload. `clientAsserted.files` maps it to the repository. |
| `entrypoint` | The path the box executed. For a `--pytest` run of a folder, `.` (the folder). |
| `args` | Arguments passed to the script, or to pytest. |
| `runner` | Optional (v1.1). `"pytest"` when the box ran pytest over the upload (`lager python --pytest`) instead of executing it. Absent otherwise. |

### 6.4 `exit`

| Field | Meaning |
| --- | --- |
| `code` | The process exit code, normalized as the CLI normalizes it (`-N` becomes `128+N`). Null for `lost` and `start-failed`. |
| `reason` | One of the values below. |
| `timeoutSeconds` | The timeout the box enforced, or 0 for none. Attached runs are capped at the box's ceiling (300 s). |
| `cancelRequestedAt` | When `/python/kill` first asked this run to stop, or null. Who asked is not known to the box; a gateway in front of it can attribute the request by the `Lager-Process-Id` header the client sends. |

| `reason` | When |
| --- | --- |
| `exited` | The process exited by itself, with any exit code. |
| `timeout` | The timeout elapsed and the box stopped the process. |
| `cancelled` | `/python/kill` asked for the stop. Takes precedence over the others. |
| `disconnected` | The client went away and the box stopped the process. |
| `start-failed` | The run was accepted but its process never started (for example a failed `pip install`). |
| `lost` | The box restarted before the run finished (§4). |

### 6.5 `outputs`

One entry per regular file in the run's output folder, hashed by the box after
the process exits. The box creates the folder when the run starts, as
`/tmp/lager-output/runs/<runId>/`, and gives the script its path as
`LAGER_OUTPUT_DIR` (`lager.output_dir()` in Python). `name` is the file's
path on the box, and `size`, `sha256` and `retained` describe the file.

- Entries are sorted by `name`. Subfolders are included. Symbolic links are
  not followed and not listed.
- At most 1000 files are listed. A run that writes more lists the first 1000
  by name, and the box logs how many it left out.
- A client older than this folder names the files it will download instead.
  Each one not already listed is added after the folder's files, and one that
  does not exist has `size` and `sha256` null.
- `retained` is true when the bytes are kept for collection (§8).
- For a `lost` run, `outputs` is empty: the run never reached the point where
  its files were final.

A client that downloads a file can check its bytes against this entry. The box
keeps the output folders of its most recent `keep` runs (§5).

### 6.6 `log`

The log is the output the box streamed, in order, as the exact
`Lager-Output-Version: 1` frames for file numbers 1 (stdout), 2 (stderr) and
3 (output channel): `<fileno> <length> <bytes>`. Empty frames, keepalive
frames (file number 0) and the exit frame are excluded.

| Field | Meaning |
| --- | --- |
| `sha256` | Hash of the log bytes. |
| `size` | Length of the log bytes. |
| `retained` | As in §6.5. |

A client that received the whole stream can compute the same hash. If it
matches, the client saw the complete output.

For a `lost` run, `sha256` and `size` describe whatever the box had captured
when it went down, and `retained` is false: the log may end mid-frame, and
nobody can say it is the whole output.

### 6.7 `retention`

| Field | Meaning |
| --- | --- |
| `mode` | The recording policy in force (§5). |
| `maxBlobBytes` | The largest log or output file the box retains. 0 in `local` mode, where nothing is retained. A `retained: false` entry with a size above this was too large. |

### 6.8 `clientAsserted`

Sent by the client with the request. The box records it but does not verify
it.

| Field | Meaning |
| --- | --- |
| `cliVersion` | The client's version. |
| `argv` | The command line. Values given to `--env` are replaced with `<redacted>`. |
| `git` | The repository containing the runnable, or null: `commit` is its `HEAD`, and `dirty` is true when tracked files have uncommitted changes. |
| `repoRelativeRoot` | The runnable's directory relative to the repository root, using `/`, or null. |
| `files` | The client's own list of what it sent: `{path, repoPath, size, sha256}`. `path` matches `code.files[].path`. `repoPath` is the file's path in the repository, or null for a file outside it. |
| `labels` | Key-value strings the launcher attached with `--label KEY=VALUE`, for example an execution ID. At most 32. |

`repoRelativeRoot` and `repoPath` are hints. A consumer that checks the
box-observed hashes against a commit uses them to find each file; if a hint
is wrong, the hashes do not match and the check fails, which is the right
outcome.

### 6.9 `scriptAsserted`

Key-values the running script recorded with `lager.record_value(key, value)`.
The box records them verbatim and does not verify them.

- Keys are 1 to 128 characters of letters, digits and `. _ : / -`, starting
  with a letter or digit. Values are strings (at most 4096 characters),
  numbers, booleans or null.
- At most 256 keys. The last value written for a key wins.

### 6.10 `safeState`

Optional, added in v1 as a minor change (§9). Present only on a box where at
least one saved net declares a `safe_state`, and then on every record: the box
puts those nets back into their safe state after the job's processes are gone,
however the job ended, and before the next job may start. Observer: the box.

| Field | Meaning |
| --- | --- |
| `ok` | True when every declared net was restored, or the restore was deliberately skipped. |
| `reason` | Why the restore ran: `job-end` here. |
| `job` | The job id the restore followed. |
| `startedAt` | When the restore started. |
| `durationS` | How long it took, in seconds. |
| `nets` | One entry per declared net, in restore order (power first, then loads, then signal outputs). |
| `skipped` | Null, or why the restore was not run: another job was still running, so restoring every declared net would have cut power out from under it. The last job to end restores the bench. |
| `error` | Null, or why the restore could not be run at all. |

Each `nets` entry has `name`, `role`, `target` (the safe state applied), `ok`,
and `error` (null when `ok`). A failed restore does not change `exit`: the
script's result is the script's result.

### 6.11 `dutState`

Optional, added in v1 as a minor change (§9). Absent in records from a box
that predates it; null when the box could not read its DUT image record.
Observer: the box.

| Field | Meaning |
| --- | --- |
| `firmware` | When the run started: one entry per debug net that lager has flashed or erased, sorted by net. Empty when it has done neither. |
| `firmwareAtEnd` | Present only when a flash or erase during the run changed the entries: the same list when the run ended. The run then ran partly against each image. |

Each entry is what lager last wrote to that debug net's target:

| Field | Meaning |
| --- | --- |
| `net` | The debug net. |
| `state` | `flashed`; `erased` after a full erase, with the image fields null; `modified` after an erase of a range, with the image fields kept but no longer describing all of flash. |
| `sha256`, `bytes` | Of the bytes the box programmed, computed on the box. These are the exact bytes of the file that was flashed, so `sha256` matches `sha256sum` of that file. It is the image's identity: no repository state is recorded, because the checkout at flash time need not be the one the image was built from. |
| `fileName`, `format` | The image file's name (no directory) and `hex`, `elf` or `bin`. |
| `address` | The load address of a `bin`; null otherwise. |
| `flashedAt` | When the flash finished. |
| `version` | The client's own label (`lager debug NET flash --fw-version`, `DebugNet.flash(version=)`). Null when none was given. |
| `verified` | True when the programmer's read-back compare passed; null when it was skipped or could not finish. |
| `source` | `cli` (`lager debug NET flash` / `erase`) or `script` (`DebugNet.flash()` / `erase()` in a `lager python` run). |
| `runId` | The run that wrote the entry, when a script did. |
| `updatedAt` | When the entry last changed. |
| `note` | Always `last written by lager`. |

An entry is what lager wrote, not a reading of the target. A flash with another
tool, or a target swapped on the bench, does not appear. Losing power does not
change an entry. A box script runs as the same user as the debug service, so an
entry identifies an image; it does not attest to it.

### 6.12 `results` and `resultsSummary`

Optional, added in v1.1 as a minor change (§9). Present only when the run
reported results through `lager.testing`: every `lager python --pytest` run,
and a plain script that called `lager.testing.measure()` or `check()`. A run
that reported none has neither field, so its record is exactly what it was
before v1.1. Observer: the script. Like `scriptAsserted`, these are what the
script reported, recorded verbatim within the bounds below and not verified.

`results` has one entry per test, in the order the tests finished. Measurements
and checks a plain script made outside any test form one entry whose `nodeid`
is the `code.entrypoint`; its `outcome` is `passed` when the script exited 0
and every measurement and check passed, else `failed` (or `error` for a `lost`
run).

| Field | Meaning |
| --- | --- |
| `nodeid` | pytest's id for the test, such as `test_power.py::test_rail`. At most 512 characters. |
| `outcome` | `passed`, `failed`, `error` (setup or teardown failed, or the run ended under the test), `skipped`, `xfailed` or `xpassed`. |
| `errorKind` | Null unless the test failed or errored. Then `assertion` (an assert, or a failed `measure`/`check`), `bench` (an instrument or probe failed: `lager.is_bench_fault`), `timeout` (the per-test timeout fired) or `exception` (any other exception). |
| `durationS` | Setup, body and teardown together, in seconds. Null for the script entry. |
| `message` | Null, or the failure or skip text, truncated to its last 4096 characters. |
| `measurements` | Each `lager.testing.measure()` the test made, in order, at most 64: `name` (the key grammar of §6.9), `value`, `lo` and `hi` (inclusive limits, null for none), `unit` (null or at most 32 characters), and `ok` (the value was within its limits). |
| `checks` | Each `lager.testing.check()` the test made, in order, at most 64: `message` and `ok`. |
| `consoleExcerpt` | Reserved for the DUT console lines captured during the test. Always null in this version. |

At most 2000 entries. `resultsSummary` counts them:

| Field | Meaning |
| --- | --- |
| `passed`, `failed`, `error`, `skipped`, `xfailed`, `xpassed` | How many entries have that `outcome`. |
| `total` | The number of entries. |
| `pytestExitStatus` | pytest's own exit status, or null for a plain script. `lager python --pytest` maps it to the process exit: 0 when it is 0, 12 when any test has `errorKind` `bench`, else 1. pytest's 2-5 would collide with lager's exit codes. |
| `reason` | Null, or why pytest ended other than by running its tests: `interrupted`, `pytest internal error`, `pytest usage error` or `no tests collected`. |

### 6.13 `identity`

Optional, added in v1.2 as a minor change (§9). Absent in records from a box
that predates it. Observer: the box, when the run started. It says which bench
and which DUT the box was connected to, as its ID net (`lager id`) recorded
them. What a UID stands for is in the project's repository, not in the record.

| Field | Meaning |
| --- | --- |
| `net` | The ID net's name. Null when the box has no ID net; both UIDs are then null too. |
| `benchUid` | The bench UID: 12 lowercase hex characters. Null when it is not set. |
| `dutUid` | The DUT UID, in the same form. Null when it is not set. |

The whole block is null when the box has an ID net it could not read: a
damaged EEPROM record, an EEPROM or USB stick that did not answer, or more than
one ID net. A record never names a bench or a DUT the box did not read. A blank
EEPROM is read as UIDs that are not set.

A UID records what the ID net held, not a check of the hardware: a board
swapped without `lager id set --dut` keeps the old DUT UID.

## 7. Privacy

- Environment variable values never appear in a record, whether passed with
  `--env` or `--passenv`.
- `boxState.nets` is copied verbatim. Do not store credentials in net
  definitions.
- Labels and script assertions are recorded verbatim. Do not put secrets in
  them.
- The log and output files are the user's data. A consumer that retains them
  takes on their handling.

## 8. Where records go

```
/etc/lager/run_records/final/<runId>.json   final records (both modes)
/etc/lager/run_records/outbox/<runId>.json  collected mode: records to collect
/etc/lager/run_records/blobs/<sha256>       collected mode: retained bytes
/tmp/lager-output/runs/<runId>/             each run's output files (§6.5)
```

- `GET :5000/run-records/<runId>` returns a final record from `final/`. It
  waits up to 10 seconds for a run that is still finishing, then answers 202.
  It answers 404 for a run the box has no record of.
- `GET :5000/run-records?limit=N&before=SEQ` lists the records in `final/`,
  newest first by `boxSequence`: `{"records": [...], "next": SEQ, "keep": N}`.
  Each entry holds `runId`, `boxSequence`, `startedAt`, `finishedAt`, `exit`
  (`code` and `reason`), `entrypoint`, `runner`, `resultsSummary`, `firmware`
  (`dutState.firmware`) and `labels`. `limit` is 1 to 500 (default 50);
  `before` returns only runs with a lower `boxSequence`, and `next` is the
  value for the next page, null on the last. `lager runs list` reads it.
- In `collected` mode, a consumer deletes an outbox record only after it has
  durably stored it. Lager never deletes from the outbox.
- A blob is safe to delete once no outbox record references it and it is
  older than an hour (§8.1).
- `GET :5000/status` reports the mode and the outbox size under
  `runRecords`.

After a run with `--download`, the CLI fetches the final record, downloads
every file in `outputs` into a new folder named after the run, and writes the
record there as `<runId>.lager-run.json`. Each file keeps its place below the
run's output folder. The CLI checks each downloaded file and the output it
received against the record, and warns on any mismatch. Without `--download`
the CLI saves nothing; the record stays on the box.

### 8.1 Writing a collector

A collector is any process on the box that takes records from the outbox and
stores them somewhere else. Lager does not ship one and does not know where
records go. This section is what a collector must do to lose nothing.

**Access.** Lager writes every file under `/etc/lager/run_records/` with mode
0600, owned by the user the Lager service runs as. The collector MUST run as
that user or as root. A collector that creates `/etc/lager/run_records` itself,
to write `policy.json` before Lager has run anything, MUST give the directory to
that user (`www-data`, uid 33): Lager cannot create `open/` in a directory it
does not own, and a `collected` box then refuses every run. The box repairs
the ownership when its service starts.

**Turning collected mode on and off.** The collector owns `policy.json`; Lager
only reads it.

- Write it atomically: write a temporary file in the same directory, `fsync`
  it, then rename it over `policy.json`. Lager must never read half a file.
- Leave it readable by the Lager service's user (mode 0644).
- Lager reads the mode when a run starts. A change applies to the next run,
  never to one in progress.
- Set `collected` only when something will collect the outbox. A collected
  box refuses runs once its disk fills (§5), so a box nobody collects from
  stops running tests.
- Setting `local` again does not empty the outbox. Records already there are
  still the collector's to take; keep collecting until it is empty.

**Reading the outbox.**

- Take only `<runId>.json` files. Ignore names that start with `.`: they are
  Lager's temporary files, not yet complete.
- Collect in `boxSequence` order, oldest first. If a record cannot be stored
  yet, stop and try it again later. Do not skip ahead of it: the destination
  then holds a later run without an earlier one.
- Store the record exactly as it was parsed. A wrapper MUST NOT change it
  (top of this document). The file's formatting is not part of the record;
  `recordHash` is computed over JCS (§2), so it does not depend on whitespace
  or key order.
- Parse integers exactly. A language whose JSON parser reads every number as
  a double (JavaScript, for one) changes integers above 2^53 - 1. Lager refuses
  to record such an integer as a script value, but the collector must not
  depend on that for the rest of the record.

**Blobs.** A record names its retained bytes by hash: `log.sha256`, and the
`sha256` of each entry in `outputs`, where `retained` is true. The file is
`blobs/<sha256>`.

- Store a record's blobs before the record, so that the destination never
  holds a record whose bytes it cannot produce.
- Check each blob against its name: its SHA-256 MUST equal the file name.
- Two records can name the same blob. Blobs are stored once per hash.

**Deleting.**

- Delete an outbox record only after the destination has stored it durably.
  After a timeout or an error, assume it has not.
- If the destination refuses a record for good (for example, it already holds
  a different record with the same `runId`), move it out of `outbox/` to a
  directory of the collector's own and keep going. Never delete it: a refused
  record is evidence that something is wrong.
- Delete a blob only when no record in `outbox/` names it **and** the file is
  more than an hour old. Lager writes a run's blobs before the record that
  names them, so for a moment a new blob is named by nothing. A
  collector that deletes it then loses that run's log and outputs.
- Never delete from `final/` or `open/`. Lager manages them.

## 9. Versioning

`schema` names the version. Adding an optional field is a minor change and
keeps `v1`. This document calls the revisions within v1 by minor number:
v1.1 added `results`, `resultsSummary` and `code.runner` (§6.12, §6.3).
v1.2 added `identity` (§6.13). Removing a field, changing a type, or changing how a value or hash
is computed requires `v2`. A consumer MUST reject a `schema` value it does not
know.
