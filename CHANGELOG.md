# Changelog

All notable changes to the Lager platform are documented here. For detailed release notes, see [docs.lagerdata.com](https://docs.lagerdata.com).

Releases 0.2.17 through 0.39.1 are in [docs/changelog/0.2-0.39.md](docs/changelog/0.2-0.39.md).

A change adds its entry as a file under [changelog.d/](changelog.d/README.md), not here; the release moves those files into a version section. Write one bullet per change, in one to three sentences: what changed for a user, and the command or API it affects. Put diagnosis, measurements, and test detail in the pull request and the release notes.

## [Unreleased]

<!-- Keep this heading, and keep it empty. Each change adds a file under
     changelog.d/ instead (see changelog.d/README.md); the release moves
     those files into a version section here. -->

## [0.71.0] - 2026-12-16

### Added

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

### Changed

- The Rust reference now covers lager-net 0.17. The Webcam page documents the view, still options, recording and stream detail that box 0.70.0 serves, and the Errors page documents `InvalidArgument` and `StreamRestartRequired`. The examples pin `lager-net` 0.17, and the Chinese pages match.

- `lager update` pulls the pre-built box image for a release tag by default, as `lager install` does, so an update no longer builds the image on the box. `--no-pull`, or `LAGER_BOX_IMAGE_PULL=0`, builds on the box instead. The first pulled update or install after a box built its own image clears the Docker build cache, which held tens of GB on some boxes. Docker cannot clear only lager's part of that cache, so this clears all of it, including the cache of anything else built on the box; a box that already ran a published image keeps its build cache.
- The box image leaves out the MCC USB-202 library, whose build was the slowest step of an on-box build. `lager update --with-usb202` builds it in for a box that uses a USB-202, and later updates keep it; `--without-usb202` takes it out again. **Upgrade note:** a box that has not made this choice but has a saved USB-202 net or an MCC device on USB keeps the library: `lager update`, `lager install` and `start_box.sh` turn support on for it and say so, and the box builds its image rather than pulling it. Pass `--without-usb202` to leave the library out; the box keeps that choice.
- The box image records whether it holds the USB-202 library, and `lager update` rebuilds a box whose support is on but whose image does not hold it (for example, after an older CLI rebuilt the image). `lager update --check` reports that rebuild, and its estimate for a USB-202-only change is a build rather than "no restart needed".
- `lager update` ends by saying how long the update took.
- When your computer cannot reach the image registry (for example, on an office network that inspects HTTPS traffic), `lager update` asks the box to look up the image instead, so the box still pulls it rather than building.
- `lager update` skips refreshing the box's package lists for the CA certificates check when the distribution's own lists are all less than six hours old, which saves a few seconds on each update. A recently refreshed third-party repository no longer counts.
- A pulled `lager update` removes the old box image after the box is back up rather than while it is down, and it no longer prints a note about an SSH key that a control plane manages unless you pass `--verbose`.
- When a pulled `lager update` needs a new oscilloscope daemon, it builds the daemon before it stops the box, while the box still serves, so the box is no longer down for that build.
- `lager install` keeps a box's USB-202 support: a box with it on builds the library into its image again, where a reinstall used to leave it out. `lager install --with-usb202` and `--without-usb202` turn it on and off, as on `lager update`.
- When your computer cannot reach the image registry, `lager install` asks the box to look up the image, so the box still pulls it rather than building. A reinstall also builds a changed oscilloscope daemon before it stops the box, and the install says how long the deployment took.
- On a terminal, `lager install` shows a progress bar, as `lager update` does, in place of several hundred lines of output. Warnings and a sudo password prompt still show, the full output goes to a log file in `~/.lager_cache/logs`, and a failed install shows its errors, its last lines and the path of the log. `lager install --verbose` shows every line, as does output to a file or a pipe.
- An install that stops part way through no longer reports success.
- `lager update` no longer prints "Shared connection to … closed." in the middle of its progress bar, and it mentions the sudo password only when the box will ask for it.
- On a box whose SSH keys a control plane manages, `lager install` no longer adds its own SSH key, which the control plane removed again, and no longer warns that it could not register that key. It uses the key that connected to the box, as `lager update` does.
- A reinstall of a saved box on a release ends with one line that gives the version and the time, without next steps, and `lager install` shows the path of its log only after a warning.
- `lager update`, `lager install` and `lager uninstall` no longer warn that the box is on an older version than the CLI and tell you to update it, since they are the commands that change it.
- With no `--version`, `lager install` and `lager update` say when a newer release is out than the one that matches your CLI, and how to get it: upgrade the CLI, then run `lager update`.
- When `lager update` builds the box image instead of pulling it (a box with USB-202 support on, a branch, `--no-pull`, or a pull that failed), it builds while the box keeps running. The box is down only for the restart, a build that fails leaves it running its current version, and an update interrupted during the build no longer leaves the box without a running container.

### Fixed

- Starting a box with `start_box.sh` now removes the old box image an image change leaves behind, and the images of the old multi-container runtime, whoever started it. Boxes no longer fill their disks with one old image per update. `start_box.sh`, `lager update` and `lager install` remove only lager's own images: other software's dangling images on the box stay, where they used to prune every dangling image on the box.

- `POST /usb/dfu` answers HTTP 400 instead of 500 when a `download` request gives `firmware` or `filename` as a JSON value that is not a string.
- The host agent's net routes (`/v1/net/open`, `/v1/net/open_driver`, `/v1/net/call`, `/v1/net/close`) answer 400 to a request body that is a JSON list, string or number, or that names a list or object as the net handle. Before, they answered 500.
- `/ble/command` answers 400 when a numeric parameter such as `timeout` or `max_messages` is a list, an object or infinite, instead of 502 as if the Bluetooth adapter had failed.
- The box's supply and battery monitor sessions (`lager supply <net> tui`, `lager battery <net> tui`) no longer stop updating when a client sends an `interval` of `inf` or a very large number. Such values made the monitor thread exit with an unreported OverflowError; non-finite intervals now fall back to 1 s and others are capped at one hour.

- A box's `POST /lock` refuses a `user` that is not a string with 400. Before, it answered 200 and reported the box locked, but the stored lock was ignored, so the box stayed unlocked for everyone.

- CLI commands no longer end with a traceback when the box or a proxy answers with a JSON array, a string or null instead of an object: `lager uart` (net list), `lager python` and `lager ble-sniffer` downloads, `lager binaries list` and `remove`, `lager supply`, `lager battery`, `lager hello`, `lager python --detach`, the box lock check, lock acquire and release, and `lager box-config audit`. A failed download shows the reply text, and `lager binaries list` and the UART net list name the box that sent the reply.
- `lager gpi --wait-for`, `lager energy NET read` and `lager energy NET stats` exit with an error naming the missing reading when the box reports a NaN or infinite value (sent as null), instead of a traceback. `--json` output still carries the null.
- `lager box-config` commands that read the box's config (`show`, the `list` commands, `diff`, `status`, `edit`, `export`, `copy`, `apply`) exit with an error naming `/etc/lager/box_config.json` when that file holds valid JSON that is not an object, instead of a traceback. The file is never read as empty, so no command replaces it without a word.

- `lager lease` exits 75 with a clear error when the lease server's reply has no lease, or a lease with no box address or holder, instead of a KeyError traceback; a lease it cannot use is released rather than left held until it expires.
- `lager gpi NET` and `lager gpo NET LEVEL` exit 1 with "box returned no level reading for net '<net>'" when the box reply holds a null or no level value, instead of ending with a TypeError traceback.
- `lager adc`, `dac`, `thermocouple`, `watt` and `eload` exit 1 with a clear error when the box's reply carries a reading that is not a number, such as a string, a list or an object. Before, they ended with a ValueError or TypeError traceback, and a "nan" or "inf" string was printed as a reading.

- On a box that uses Tailscale DNS (MagicDNS), `lager install` now gives the box's containers Tailscale's resolver as well. Before, a container could not resolve a tailnet name such as `host.example.ts.net`, so a service that reaches its control plane by that name could not connect, even though the box itself could.

- The CLI reference for `lager debug`, `ssh-setup`, `terminal`, `solar` and `webcam`, and the Python thermocouple reference, now match the code: the `--halt`/`--no-halt` conflict, control-plane-managed boxes in `ssh-setup`, what Ctrl+C and blocked `uart` commands do in the terminal, solar's default net and PV-mode behavior, the 16-pixel `--max-size` minimum, and the thermocouple `close()` method and errors.

- `lager lease` now renews a lease at an interval based on the TTL the lease server granted, not the one requested, so a lease granted a shorter TTL no longer lapses while the command runs.
- An FTDI interface written with a non-ASCII digit (for example a superscript digit) is now refused with the usual invalid-interface error on gpio nets, and ignored as a channel suffix on debug nets. Before, one such digit raised an unrelated error and another was read as interface D.
- The `lager dac` reference names its first argument `NET_NAME`, as `lager dac --help` does.

- `lager boxes`, `lager nets`, `lager instruments`, `lager logs size` and the other listings that sort names no longer end with a ValueError traceback when a box, net or instrument name holds a superscript digit such as `²`. `lager scope NET trigger edge --source ²` is now refused as a source that is no channel, not a traceback.
- `GET` and `PUT /nets/<name>/metadata` now report `shadowed_by_override` from the last `bench.json` `net_overrides` entry for a net, the one the MCP bench loader applies, not the first.
- `lager energy`, `lager eload state`, `lager audio`, `lager hsm`, `lager ble`, `lager blufi`, `lager ble-sniffer` and `lager webcam` exit 1 with an error naming the action when the box's reply carries a `value` that is not an object, not a TypeError or AttributeError traceback. In `lager webcam start-all`, `stop-all` and `url-all`, such a reply fails that webcam only.

- The box's debug service exits as soon as it is asked to stop. It used to wait until Docker killed it, so every container stop, and so every `lager update`, took 10 seconds longer than it needed to.
- A pre-built oscilloscope daemon is linked inside the image it is built for, even when its sources have not changed, and a daemon build that cannot replace the old binary reports a failure rather than success. `lager install` no longer warns when it skips the daemon build because there is nothing to build.
- A slow image cleanup at the end of `lager update` no longer stops the update with a traceback before it records the new version.
- Each `lager update` and `lager install` now removes all of the box's old, unused lager images, not only the one that update replaced. That includes images left from before this release, so a box that had piled them up gets its disk space back in a single update. Other software's images on the box are never touched.
- `lager uninstall` removes only lager's own images, and its dry run lists only those. It used to remove every unused image on the box, including other software's.
- `lager install` on a box with nothing installed no longer warns that its lock request got no answer, and the time it reports no longer includes how long you took to answer its last question. A sudo password prompt during install now starts at the beginning of the line.
- `lager update --check` estimates a full build on the box at about 11 minutes, the measured time, instead of 6.

## [0.70.0] - 2026-12-10

### Added

- `lager webcam NET view` shows the zoom, pan and orientation of a running stream, and changes them in one step: `--zoom`, `--zoom-by`, `--center`, `--pan`, `--region`, `--rotate`, `--flip-h`, `--flip-v` and `--reset`. It names each value that it had to clamp. The Python API has the same as `view()` and `set_view()`.
- `lager webcam NET status` shows if the stream runs, the capture mode, the frame rate, the age of the newest frame, and the part of the picture on screen.
- `lager webcam NET snapshot` can save a part of the picture and leave the stream as it is: `--region`, or `--center` with `--zoom`. `--full-res` takes the frame at the camera's largest resolution, `--max-size` scales it down, `--grid` draws a coordinate grid, and `--fresh` waits for a frame that the camera took after the command started. In JSON mode the output describes the frame. `snapshot()` in the Python API takes the same options.

- A Mac Box's webcam has a name, modes and `snapshot --full-res`, as on a Linux Box, and a mode the camera does not offer is refused.
- A Mac Box's webcam controls can be set from the viewer page and with `set_control` and `lock_controls`: exposure, focus, gain, brightness, contrast, saturation, sharpness, backlight compensation and power line frequency. White balance cannot be set on a Mac.
- A Mac Box's webcam stream asks macOS for camera access itself, and `lager webcam NET status` says when access is waiting or denied, and where to allow it.

- `lager webcam NET record` saves a short video of a running stream as an MP4 file: `--duration` (0.5 to 60 seconds), `--fps`, `--max-size` and `--out`. The video shows what the stream shows and keeps the time of the scene. A recording stops when its file is 64 MB, and the command says so. The output gives the number of camera frames in the video, and in JSON mode it describes the video. The Python API has the same as `record()`.

### Changed

- The CLI reference now describes the JSON output of `audio`, `router` and `whoami`, and the `--json` net listings of `adc`, `gpi` and `thermocouple`. It also covers the `--json` flag of `logic` and `scope`, and the listing columns of `custom`.
- The `diagnose` reference page now gives the `--type` rule, the USB fields, the exit codes and the 404 note. The `ssh` page covers `Ctrl-C`, a missing `ssh` client and a local Mac box.
- The `login` reference page notes that you can give one credential and get a prompt for the other. The Chinese CLI reference pages match.

- The Python HSM reference now has Method Reference sections for `echo`, `blink`, `get_object_info`, `get_public_key` and `delete_object`. It also gives the 1 to 16 domain range and the default key capabilities.
- The `install-wheel` reference page states the 20 MB wheel size limit. It also says the box stops the uninstall and install steps after 300 seconds.
- The `energy` reference page states that `read --duration` and `stats --duration` take a finite value greater than 0, and exit with code 2 otherwise.
- The supply examples in the interacting-with-nets guide pass `--yes`. The guide says when a missing `--yes` exits with code 8. The Chinese pages match.

- The `lager i2c` reference gives exit code 2 for a `write` with no data or empty data. It also states that `transfer` refuses `--data` together with `--data-file`.
- The `lager ble` reference describes the real `scan`, `connect` and `disconnect` output: the device count, the empty-scan messages, the JSON reply, and UUIDs cut to 8 characters followed by `...`.
- The `lager battery` reference shows the real one-line `state` output and lists the `nicd` alias, slot numbers and built-in models that `model` accepts. It also gives the 0.001 to 6.1 A box range for `ocp`.
- The CI guide shows `lager debug flash --bin FILE,ADDRESS`, and the Troubleshooting steps for `lager supply clear-ovp` and `clear-ocp` include `--box`.
- The Python reference corrects the U3 DAC readback, `get_wifi_status()` states, the router `wait_for_wireless_ready()` and `reset_to_defaults()` scope, and the USB `recover()` scope.

- The Rust reference now covers lager-net 0.16. A new Audio page documents the audio net, and the Box Setup page documents the GPIO power-up level calls. The BLE sniffer page gives the 502 status for a failed capture. The examples pin `lager-net` 0.16, and the Chinese pages match.

### Fixed

- `lager solar <net> irradiance <value>` and `lager solar <net> resistance <value>` on an EA solar simulator report an error when the write fails. Before, the command printed the requested value (or the old read-back) as if the set had happened; it now fails with the error the write raised.
- `lager.pause(interactive=True)` stops its inspection console and removes the partly written breakpoint state file when the breakpoint fails to start, for example on a label that is not JSON-serializable. Before, the console kept serving the script's variables for the rest of the run.
- A box lock file whose holder is missing or empty reads as unlocked. Before, `lager boxes lock`, `lager boxes unlock` and the lock heartbeat failed or refused on every call until a forced unlock.
- The box's USB instrument lock (`lager.util.device_lock`) keeps the lock when it cannot write its PID into the lock file, for example on a full `/tmp`. Before, the open waited out the whole timeout and failed with "locked by another process".
- `POST /python` on the box answers a `timeout` field that is not a non-negative integer with 400 and starts no job. Before, a non-integer was answered 500, and a negative value started a job that exited 125 at once.
- A `box_config.json` that is not valid UTF-8 is reported as invalid JSON by the box-config renderers, and the docker-args renderer writes its empty arrays as for any other unreadable config. A last-applied snapshot with the same damage reads as no snapshot instead of failing `restore-applied` and `applied-show` with a traceback.

- `PUT /nets/<name>` and `POST /nets/power-up` on the box answer 400 to a JSON body that is not an object. Before, a list, string or number body was answered 500. An empty list, an empty string, `0` or `false` sent to `POST /nets/power-up` ran the plan; these bodies are answered 400 now.
- `PUT /nets/<name>` answers 400 to a `name`, `role` or `instrument` that is not a string, and writes nothing. Before, a list `name` was saved, and every later saved-net lookup on the box failed.
- `POST /uart/net/stream` on the box answers 400 to a body that is not a valid JSON object. It also answers 400 to an `overrides` value that is not an object. Before, each was answered 500.
- `lager nets state` shows each LabJack net's own read error when the GPIO, ADC and DAC groups of one device fail for different reasons. Before, every unreadable net showed the error of the first group that failed. The box's `POST /labjack/batch_read` response adds an `X-Lager-Device-Errors` header that maps each net to its error.
- The BluFi client used by `lager blufi` drops a whole message when one of its fragments fails its checksum. Before, the client parsed a truncated message, or put the bad message's bytes in front of the next one. The read sequence also wraps after 255, so long sessions no longer log a false sequence mismatch on every frame.

- An I2C `read` or `transfer` with a negative byte count is refused with an error. This applies to the box's `POST /net/command` and to a box script that calls `I2CNet.read` or `write_read` on an Aardvark net. Before, an Aardvark ran an address-only transaction and returned no data as a success.
- The macOS host relay answers 400 and closes the connection for a negative `Content-Length` or any `Transfer-Encoding` header. It also closes the connection after any other bad `Content-Length`. Before, bytes after such a request could be read and forwarded as a further request on the same connection.
- The Keithley battery simulator setters used by `lager battery` (`soc`, `voc`, `batt-full`, `batt-empty`, `capacity`, `current-limit`, `esr`, `ovp` and `ocp`) refuse NaN, infinity and values that are not numbers, and write nothing to the instrument. A valid value is sent as the number it was parsed to. Before, a NaN value passed every range check and was sent to the instrument.
- The MCC USB-202 ADC, DAC and GPIO drivers release the uldaq device handle after each read or write, also when disconnecting from the unit fails. Before, a failed disconnect, for example after an unplug, kept the handle open until the process ended.

- **A `.lager` whose top level is not a JSON object no longer crashes the CLI.**
  A file such as `["x"]`, or a `DEVENV` or `DEBUG` entry that is not an object,
  made `lager defaults` and other commands fail with an internal AttributeError.
  Such a file now reads as empty, and `lager devenv` and `lager exec` name the
  problem instead.
  `lager python` also skips an `includes` entry whose source is not a string.
- **`lager debug` refuses a signed or underscored address or size.** `memrd`
  and `--erase-start` read `-16` as address -16, and `--erase-size 0x1_0` was
  read as 16. A sign or an underscore in these values is now a usage error.
- **`lager exec` and `lager devenv terminal --attach` use `/bin/bash` when the
  `.lager` DEVENV `shell` is empty.** Docker was handed an empty command and
  failed with an error that did not name the setting.
- **`lager i2c` and `lager spi --fill` refuse hex input that is not hex
  digits.** A sign, an underscore or a doubled `0x` prefix was accepted, so
  `lager i2c` sent `+5` as 0x05 and `--fill 0x1_0` sent 0x10. These now exit 2.
- **`lager box-config audit` handles more `--since` and `--tail` input.** A very
  long `--since` such as `1000000d` lists every entry instead of a traceback, a
  malformed `--since` fails before the box is contacted, and a negative `--tail`
  is a usage error. Entry timestamps without a UTC offset are read as UTC.
- **`lager whoami --help` describes what it prints.** It claimed to show when
  each session expires and which boxes each server gates; the text output shows
  the server, the account and whether the session works. Gated boxes appear
  with `lager --output json whoami`.

- **A group-level `--box` now reaches the subcommand in `lager supply`,
  `eload`, `battery`, `scope`, `logic` and `usb`.** A command such as
  `lager supply --box B supply1 enable --yes` used `--box` only to list nets,
  so the subcommand acted on the default box. A subcommand's own `--box` still
  wins.
- **`lager spi read` and `lager spi transfer` refuse a negative NUM_WORDS.** A
  negative count is now a usage error (exit 2), as it is for the `lager i2c`
  byte counts.
- **The box refuses a negative SPI word count.** A `transfer` dropped words
  from the end of the data, and a `read` ran an empty transaction, and both
  reported success. The box HTTP route and the `SPINet` Python API now return
  an error instead.
- **`lager debug gdbserver --rtt-channel` refuses a negative channel.** A
  negative channel could stream another probe's RTT output. It is now a usage
  error.
- **`lager box-config pip add` accepts a version spec with several clauses.**
  A spec such as `requests<3,>=2` was looked up on PyPI as `requests<3,`, so
  it was reported as not found and refused. The lookup now uses the bare
  package name.

- **`lager python` no longer hangs when a script sends a large object with
  `lager.output()`.** The box sends an object larger than about 1 KB in
  several stream frames, and the CLI looped on the partial object at full CPU.
  It now waits for the rest of the object.
- **`lager uart --sessions` reports an error when it cannot read the box's
  reply.** An error status or a reply that is not a session list printed
  "No UART sessions are active" and exited 0. It now exits 1, and JSON mode
  writes the error envelope instead of an empty session list.
- **`lager python --continue`, `lager python --console` and `lager router
  add-net` report a box reply that is not a JSON object as an error.** An
  HTML page or a JSON array in the reply ended these commands with a Python
  traceback.
- **`lager adc`, `thermocouple`, `dac`, `watt` and the `lager eload` mode
  commands report a missing reading as an error.** The box sends a NaN or
  infinite reading as null, and these commands ended with a Python traceback.
  They now exit 1 with an error that names the quantity and the net.
- **A net name with `#` or `?` no longer changes or deletes a different
  net.** `lager router add-net`, `lager nets delete`, `lager nets
  set-power-up` and the Net Manager sent the name in the URL unquoted. The box
  read only the part before the `#` or `?`, so it could delete the net with
  that shorter name.
- **`lager python --label` refuses a label key that ends in a newline.** The
  box dropped such a label from the run record without a message. The CLI now
  refuses it as a usage error.

- A webcam snapshot taken right after a zoom, pan, turn or mode change shows the change. Before, it could be a frame from before the change.
- When a webcam stream is turned or flipped while zoomed in, the same part of the picture stays in view.
- `lager webcam NET <unknown command>` names the unknown command. Before, the error named the net.
- A webcam stream's `/api/zoom/set` and `/api/pan/set` ignore `nan`. Before, the zoom went to the maximum and the pan to the edge.
- A webcam stream whose capture stopped, because the camera did not open again after a mode change, starts to capture again on the next request for a frame. Before, it had no frames until the stream was stopped and started.
- When a box is too old to have a `lager webcam` command, the command exits `9` and names the update to run. Before, it exited `2` with `Unknown action`.

- A webcam stream finds its camera again after the camera is unplugged or reset on its USB port, even under another `/dev/videoN`. Before, the stream had no frames until it was stopped and the camera replugged.
- While a webcam stream's camera is away, `lager webcam NET snapshot` is refused instead of returning the last frame, and `lager webcam NET status` reports 0 fps and says the camera stopped delivering.
- On a Mac Box, a webcam stream follows its camera by its AVFoundation ID, so it never opens the Mac's own camera in place of an unplugged one.
- `lager webcam NET start` returns once the stream answers, so a snapshot sent right after it works. Before, a snapshot on a Mac Box could fail with "connection refused".

### Security

- The macOS host agent holds at most 1024 objects (nets, drivers, sessions and iterators) for one script, and refuses to open more with a `RuntimeError`. Before, a script could grow the agent's memory without bound. A refused net or driver is never built, so it claims no instrument.

- A net's `max_voltage` and `max_current` ceilings now cover the box routes the CLI uses for these settings. They cover `POST /supply/command` `ovp` and `ocp`, the `lager battery` `voc`, `batt-full`, `batt-empty` and `current-limit` setters, and `lager eload` `cc` and `cv`. Before, these settings were sent to the instrument even above the net's ceiling.
- The ceilings also cover driver methods called directly over the box's `/invoke`: an e-load's `current()` and `voltage()`, a Keysight supply's `set_voltage()` and `set_current()`, and a Keithley battery's `set_ovp()` and `set_ocp()`. A setpoint given by keyword, such as `set_current(current=9.0)`, is checked like a positional one. Nets with no ceiling are not affected.
- The box's MCC USB-202 GPIO driver reads the keys of its state cache file, `/tmp/usb202_gpio_cache.json`, as literal values and skips any other key. Before, each key was passed to `eval`, so a local user who could write that file could run code in the box process.

- **`lager install --ip <mac> --firewall-allow <CIDR>` puts a pf firewall in
  front of the Box's ports.** Ports 9000, 8301, 8100, 8765 and 8085 then
  accept connections only from that Mac, Docker Desktop's VM network and the
  listed networks. A launchd job loads the rules again at every boot, and
  `lager uninstall` removes both. Without the option, nothing changes: the
  ports stay open to that Mac's network, with a warning.
- **`lager update` keeps the firewall state of a Box on a remote Mac.** It
  loads the existing pf anchor again and adds none.
  `lager update --firewall-allow <CIDR>` writes the anchor with the given
  networks. On a Linux Box, `--firewall-allow` is a usage error.
- **On a Mac, a Box at a loopback address is this Mac's Box only when a Box
  is installed on this Mac.** Any Box saved at `127.0.0.1`, `localhost` or
  `::1` counted, including one reached through a port forward. With no local
  install, `lager install`, `lager update`, `lager uninstall`, `lager ssh` and
  other commands that use SSH now stop with an error for such a Box.

## [0.69.0] - 2026-12-07

### Added

- New `audio` net type: a microphone net that listens to a device and checks it makes (or stops making) noise, for tests such as "is the motor vibrating". It runs on the microphone of a Logitech BRIO, which can back an `audio` net and a `webcam` net at the same time. `lager audio NET level|noise-floor|detect|wait-for-sound|wait-for-silence|record` and the Python `Net.get(name, NetType.Audio)` report levels in dBFS, optionally for one frequency band (a motor's hum shows in its band long before it moves the room's overall level), and `detect` and the `wait-for-*` commands exit 1 when the answer is no. Run `lager update` so the box gets `alsa-utils` and the udev rule for the BRIO's sound card. Audio nets also work on a Mac box, where the host agent records the BRIO's microphone: run `lager install` again so the agent gets its audio package.

- **`--json` on every `lager scope` and `lager logic` command.** Before, most
  of them took JSON output only from `LAGER_OUTPUT=json`.

- **The agent docs say what lager enforces.** A new "What Is Enforced" section
  on the `lager agent` page, the read-only mode section, the agent skill and
  the `AGENTS.md` / `CLAUDE.md` block now say that only `LAGER_READ_ONLY=1`
  stops a command: the safety classes and the guide are advice the agent
  reads. Set `LAGER_READ_ONLY=1` for an agent that runs without a human.

### Changed

- **`--json` output that was a JSON array is one JSON object.**
  `lager hsm NET objects --json` prints `{"netname", "objects": [...]}`,
  `lager drivers list --json` prints `{"drivers": [...]}`,
  `lager nets state --json` prints `{"nets": [...]}`, each
  `lager box-config <group> list --json` prints an object named for its field
  (for example `{"pip_packages": [...]}`), and `lager box-config audit --json`
  prints `{"entries": [...]}`. Read the list from that field.

- **`lager debug NET erase --quiet` asks for confirmation.** `--quiet` drops
  the warning lines but no longer skips the confirmation, so only `--yes`
  approves an erase. Where no human can answer, the erase exits 8.

- **A command that only reads no longer takes the box lock.** `lager adc NET`,
  `lager supply NET voltage` with no value, `lager usb NET state` and the other
  reads examine the lock and stop with exit code 6 when another holder has the
  box, but do not take it. So a read does not show the box as in use to other
  users. A command that can change the bench takes the lock as before.
  `ble-sniffer capture`, `scan` and `rssi` also take it, because they keep the
  sniffer in use for a long time.

- **More failures exit with the code that names them.** A usage mistake exits 2
  (`gpo` with no level, `debug flash` with no image, `arm move` out of bounds, an
  invalid BLE address, `scope trigger edge` with no option, `scope display zoom`
  with a bad factor). A box name that is not saved exits 3 in `install`,
  `uninstall`, `logs` and `defaults add`, with the same message as other
  commands. A custom net or driver that is not on the box exits 3. A box image
  without `/drivers` or the bench manifest exits 9. These exited 1 before.

- **`lager debug NET erase --json` asks for confirmation.** `--json` used to
  skip it, so an agent that asked for JSON output erased the chip without
  asking. Add `--yes` once a human approves the erase. With `--json`, the
  output is one JSON object, and a failed erase puts the programmer's output in
  the error envelope.

### Fixed

- **The `LAGER_READ_ONLY` refusal names one fix: ask a human.** Its error
  envelope also listed "unset LAGER_READ_ONLY", which an agent can read as a
  next step. Turning read-only mode off is the human's decision.

- **`lager agent guide` prints the guide as text in JSON mode.** With
  `LAGER_OUTPUT=json`, which the guide itself tells agents to set, it printed
  the whole document as one JSON string. `--list` still prints JSON.

- **A missing instrument exits 3 (`not_found`).** When the box reports that a
  net's instrument is not on USB or does not answer (for example
  `LJME_DEVICE_NOT_FOUND`), the command exits 3 with `lager instruments` and
  `lager nets` as fixes, instead of 1 with no fixes.

- **A box that does not accept a connection exits 4 (`unreachable`)
  everywhere.** `lager hello` and other commands gave 5 (`timeout`) for a
  connect timeout, which net commands report as 4. A box that accepts the
  connection and then does not answer still exits 5.

- **A command's own `--json` keeps stdout for the JSON object when it asks
  for confirmation.** The question and a "no" go to stderr; with stdin piped,
  the question is a JSON warning line and the answer is read from stdin.
  `lager nets apply-power-up` asks through the same confirmation as other
  commands, so "no" exits 7.

- **`lager usb` keeps the JSON output contract.** In JSON mode, or with the new
  `--json` on each subcommand, a command prints one JSON object with the box
  result. A failure is the error envelope with an exit code that names the
  cause: 3 for a hub the box cannot find, 4 or 5 for a box that does not
  answer, 9 for a box image without the USB command. (#930)

- **`lager scope NET stream` keeps the JSON output contract.** `stream status`,
  `stream stop` and `stream config` print one JSON object in JSON mode. A
  failed `stream capture` or `stream start` with `--json` prints the error
  envelope on stderr and nothing on stdout, with the hint from the box, such as
  the command that starts the stream, in `fixes`. (#931)

- **Net listings print JSON in JSON mode.** `lager adc --box X` and the listing
  of each other net group print `{"nets": [...]}` instead of a table.

- **A command's own error is the error envelope in JSON mode.** An error that a
  command raised as a plain Click exception, such as a failed `ble-sniffer`
  capture download, was printed as text.

- **`lager battery model-create` rejects a file that is not CSV text with a
  clear error.** On Python 3.10, a file with a NUL byte ended the command with
  a traceback, and a binary file did the same on every version.

- **Every command keeps the JSON output contract.** In JSON mode
  (`LAGER_OUTPUT=json` or `lager --output json`), each command prints one JSON
  object on success and nothing on stdout on failure, and each stderr line is a
  JSON error or warning. This now includes `logic`, the `scope` cursor, display
  and bus-trigger commands, `solar`, `router`, `arm`, `ble`, `blufi`,
  `ble-sniffer`, `i2c`, `spi`, `webcam`, `hsm`, `watt NET`, `box-config`,
  `binaries list`, `drivers`, `custom`, `logs`, `whoami` and `agent guide`. A
  test runs every command in the CLI in JSON mode and fails on any change that
  breaks the contract.

- **`lager uart NET --duration N` in JSON mode prints one object** with the
  serial text in `output`, the byte count and what stopped the read, instead of
  streaming. A held net is the error envelope with the take-over command in
  `fixes`. An `--until` pattern that does not appear exits 5.

- **`lager debug status` and `lager debug disconnect` no longer print a
  traceback** when the box's debug service refuses the connection. They exit 4
  with the error envelope, as `debug gdbserver`, `health`, `memrd`, `reset` and
  a failed auto-connect now do. A timeout exits 5.

- **A plain-text line on stderr in JSON mode is a JSON line.** A command that
  still writes one gets the error envelope when it fails, or a JSON warning when
  it succeeds, so a caller that parses stderr as JSON lines does not break.

- Box HTTP routes answer a request body that is not valid JSON with 400 "Request body is not valid JSON", and a body or `params` that is not a JSON object (including `null`) with 400 "Request body must be a JSON object" or "params must be a JSON object", instead of a 500. This covers `/custom-devices/assign`, `/custom-devices/remove`, `/wifi/command`, `/usb/command`, `/usb/dfu`, `/ble/command`, `/blufi/command`, `/supply/command`, `/battery/command`, `/binaries/remove` and the `/lock`, `/lock/heartbeat` and `/unlock` routes.
- The python-exec service's `/binaries/remove`, `/python/kill` and `/python/attach` answer a malformed, non-UTF-8 or non-object JSON body with 400 instead of 500, and `/binaries/remove` on either server answers a `name` that is not a string with 400.
- `POST /supply/command` and the supply TUI's `supply_command` Socket.IO event refuse a `value`, `ocp` or `ovp` that is a string, list or boolean, instead of answering 500 or failing in the driver.
- `lager binaries add`, `list` and `remove` show the box's HTTP status and reply text when the box answers an error that is not a JSON object, instead of a JSON decode error or `'list' object has no attribute 'get'`.
- The box MCP `read_file`, `write_file` and `list_dir` tools answer a path containing a NUL byte with an `{"error": ...}` reply instead of raising.
- A box arm `move` or `move_by` with `timeout` 0 is refused with 400 instead of running with the 15 s default.

- SPI on an FT232H refuses a word that does not fit the word size, as the LabJack and Aardvark backends do, instead of masking it down and sending a different value. Every backend refuses a negative word from a Python script.
- A custom-driver number too large for a float is a 400 naming it, not a 500: as a `float` argument to a driver action, or as a `min` or `max` bound in `lager_driver.json` at install.
- The box debug service answers a request with a non-integer or negative `Content-Length`, a body that is not UTF-8, or JSON that is not an object with a 400 instead of a 500. The Python service answers a negative `Content-Length`, and a malformed `PUT /nets/<name>` body, with a 400. A negative `Content-Length` no longer leaves the request waiting for the client to close the connection.
- `lager ble` and `lager ble-sniffer --follow` refuse a Bluetooth address followed by a newline or one that is too long, on the CLI and on the box.
- The box BLE `scan` and `info` actions and the BluFi `scan`, connect timeout and `wifi-scan` `scan_timeout` range-check to 0.1-300 seconds. A negative, NaN, infinite or oversized value is a 400, and an explicit 0 is refused instead of replaced by the default.
- The box safety interlock refuses a NaN voltage or current setpoint (or a NaN `ovp`/`ocp` trip) on a net with a ceiling, and `PUT /nets/<name>/safety-limits` refuses a NaN, infinite or too-large ceiling.
- `POST /net/command` refuses a NaN, infinite, non-numeric, list or object number with a 400 before the instrument is reached: e-load and solar setpoints, the `dac` set value, the gpio `wait_for_level` options, `arm` coordinates and the watt-meter and energy-analyzer `duration`. A negative watt-meter duration, gpio timeout or poll interval, and a gpio scan count below 1, are refused too.

- **A malformed `/etc/lager/bench.json` no longer breaks net metadata or the
  box MCP server's bench view.** A `bench.json` that is not UTF-8 or cannot be
  read, or whose `net_overrides`, `dut_slots` or `interfaces` value is not a
  list, is read as having none of those entries. Before, `PUT
  /nets/<name>/metadata` saved the change and then answered 500, `GET` on that
  route answered 500, and the MCP server dropped every saved net.

- **One entry in `/etc/lager/saved_nets.json` that is not an object no longer
  breaks every net lookup on the box.** The entry is skipped, and a file that
  is not UTF-8 reads as empty. The next `PUT /nets/<name>/metadata` rewrites
  the file, which drops the skipped entries from it.

- **The box `/status` health probe no longer answers 500 on a damaged
  `saved_nets.json`.** A file that is not UTF-8 or cannot be read, a top-level
  object, or a non-object entry is skipped, and a net whose `tags` or
  `test_hints` is a number is left out without dropping the nets after it.
  `GET /box-metadata` reads a `box_metadata.json` that is not UTF-8 as no
  description.

- **The box `/lock`, `/lock/heartbeat` and `/unlock` routes no longer fail with
  a server error on a malformed lock.** An infinite `ttl_seconds` falls back to
  the default, a timestamp without a UTC offset is read as UTC, and a lock file
  that is not UTF-8, or whose `ttl_seconds` is not a number or whose timestamps
  are not strings, reads as no lock, the same as a file that does not parse.

- **Run records refuse a value that ends in a newline.** A run ID, a
  `lager.record_value` key, a label key, a `--passenv` name, a Git commit or a
  file hash with one trailing newline passed the box's checks, so a run ID
  could name a record file with a newline in it.

- `lager gpi --wait-for` refuses a negative `--poll-interval`, and a `--scan-rate` or `--scans-per-read` below 1, as a usage error before anything is sent. A negative poll interval used to reach the box and fail there.
- `lager defaults delete` (every subcommand) and `lager defaults delete-all` exit 7 when the confirmation prompt is answered "no", instead of 0. `lager logs clean` also exits 7 on a "no", instead of 1.
- `lager uart` exits 4 when it cannot reach the box and 5 when the connection times out, as other commands do, instead of 1. `lager uart -i` on a system without a POSIX terminal shows the whole error with its fix, instead of only the headline, and no longer retries it as a connection failure.
- Hex options (`lager scope` trigger `--address` and `--data`, the address in `lager debug flash --bin FILE,ADDR`) refuse a sign, an underscore or spaces. `--address -1` used to send -1 to the box, and `1_0` was read as `0x10`.
- `lager spi write` and `lager spi transfer --data` split a run of hex into 16-bit and 32-bit words, as the help says. Only 8-bit words were split, so a run longer than one 16-bit or 32-bit word was refused as too wide. Hex data with a sign or an underscore is refused.
- `lager python --download` keeps the run folder in the current directory. A `runId` in the box's record such as `../x` or an absolute path wrote the folder outside it; a `runId` that is not a plain name is now ignored.
- `lager dut add-doc` and `lager dut edit` stop with an error when the box's `bench.json` is not valid JSON or not a JSON object. Before, they wrote back only the DUT block, which deleted every other key in the file.
- `lager debug` reads an unusable debug net cache file as empty instead of ending with a traceback. A `~/.lager_cache` that cannot be created no longer stops every `lager` command at start-up.
- `lager boxes lock` and `lager boxes unlock` no longer end with a traceback on a reply that is not JSON or has a null `lock`.
- Lock messages name a GitLab CI holder correctly when the project path has a group, such as `group/project`, or the job name contains a colon.

- **`lager gpo NET LEVEL --hold --json` prints one JSON object.** The note
  that `--hold` has no effect now goes to stderr, so it does not follow the
  JSON object on stdout.
- `lager python` and `lager drivers install` leave a Python virtual env out of the upload when the command runs from outside the project directory or the env sits in a subdirectory. Before, the env was zipped and sent to the box unless it was at the top of a project run from that same directory. A folder whose name only starts with a venv's name, such as `venvdata/`, is no longer left out with it.
- A `%` in a `.lager` value, such as a devenv command saved with `lager devenv add stamp 'date +%s'`, no longer makes `lager debug` stop with a traceback when it reads the project `.lager`. Values are now read literally, so `%%` and `%(name)s` also come back unchanged.
- `lager wifi delete-connection` exits 7 when the confirmation prompt is answered "no", as other confirmations do, instead of exiting 0.
- `lager wifi connect` and `delete-connection` count the SSID length in UTF-8 bytes, so an SSID over the 32-byte 802.11 limit is refused even when it has 32 or fewer characters.
- `lager usb --json NET COMMAND` and `lager usb NET --json COMMAND` print JSON. The group's `--json` was ignored, and after the net name it failed with "No such command '--json'".
- `lager boxes add` and `lager boxes edit` refuse an address with a newline inside it, such as `box\n.example.com`. The hostname check accepted a label that ended in a newline.

- Numeric options and arguments that set a duration, timeout, frequency, level or setpoint refuse `nan` and `inf` before anything is sent to the box. Most are now a usage error (exit 2), including `lager supply` `--ocp`/`--ovp`, `lager solar`, `lager arm move`/`move-by`, `lager energy`, `lager watt`, `lager gpi`, `lager uart --duration`, `lager debug gdbserver --duration`, `lager blufi`, `lager usb cycle --off-time`, `lager dmm --nplc`/`--range`, `lager logic` triggers and cursors, `lager scope` triggers, stream config, zoom and cursors, and custom-driver float settings.
- `lager battery` and `lager eload` setpoints refuse `nan` and `inf` with their usual out-of-range error (exit 1), and `lager scope scale`, `timebase` and `stream capture --duration` refuse `nan` with their range error instead of reaching the box or crashing.
- `lager supply voltage` and `current` refuse a `nan` or infinite setpoint, and `lager ble scan --timeout` refuses `nan`, as usage errors.
- `lager energy read`/`stats` and the `lager watt` read commands refuse a `--duration` of zero or less, which the box took and, on a PPK2, turned into negative energy and charge. `lager gpi --wait-for` refuses a negative `--timeout`, which ended in a traceback; `--timeout 0` still checks the level once.
- `lager i2c` and `lager spi` refuse an infinite `--frequency` such as `inf` or `1e400` as a usage error instead of a traceback.
- `lager i2c write` refuses empty DATA (`0x`), an empty `--data-file` or no data as a usage error (exit 2) instead of sending a zero-length write. `lager debug memrd` refuses a LENGTH of 0 or below before it contacts the box.
- `lager.pause()` treats a `nan` or infinite timeout, from its argument or `LAGER_BREAKPOINT_TIMEOUT`, like any other invalid value and uses the default, instead of blocking forever.

- The CLI reference now matches the commands on more pages:
  - `blufi`: what each command prints, the empty-result messages and JSON mode.
  - `defaults`: the `delete` prompt, the `Aborted!` line, exit code 7 on a "no", and that `LAGER_BOX` outranks the saved default box.
  - `devenv` and `drivers`: prompts and defaults, printed messages, `show` and `--info` output, exit codes, and what `${PROJECT_ROOT}` means.
  - `exec`: the `--user` and `--group` defaults, the `--env` and `--passenv` rules and the exit codes.
  - `install` and `uninstall` with neither `--box` nor `--ip`.
  - `lease`: more exit statuses and how signals reach COMMAND.
  - `logs`: timeouts, and exit code 7 when `clean` is declined. `boxes delete`: its prompts.
  - `python`: the detach output, the `--passenv` and `--download` errors, `--signal` names and Ctrl+C.
  - `thermocouple`: the argument name and the net address in the example.
  - `usb`: exit codes 1, 5 and 6.
  - `watt`: the JSON shape of one reading, the `--duration` limits and the timeout.
  - `webcam`: listing webcam nets with `lager webcam --box`.
  - `dut edit`: the `$VISUAL` fallback.

- The CLI reference pages for `lager supply`, `battery`, `spi`, `i2c`, `uart`, `logic`, `dac`, `adc`, `eload`, `defaults`, `energy`, `solar`, `gpo`, `gpi`, `webcam`, `ble`, `ble-sniffer`, `dmm`, `arm`, `binaries`, `boxes`, `terminal`, `hsm`, `hello`, `logs`, `nets` and `instruments` now match the commands: exit codes, value ranges, defaults, output text and `--json` shapes.
- `lager nets state --json` is documented as the object `{"nets": [...]}`, not an array.
- The `lager energy` page gives the real command timeout: `--duration` plus 30 seconds, at least 30 seconds, not 120 seconds.
- The Rust `dmm` reference says a box older than 0.62.0 answers HTTP 404 (`Error::Box`) for the dmm role, not HTTP 501.

- `lager nets add`, `add-batch`, `add-all` and the net TUI refuse an FTDI FT232H or FT2232H `gpio` net on an ACBUS pin (AC0-AC7, 8-15), and the box refuses one saved to it with `PUT /nets/<name>` and no longer offers those pins in a scan. The GPIO driver can drive only AD0-AD7, so such a net used to save and then fail at its first read or write; one already saved now fails with an error that names the pin and says to move it to an AD pin.

- `scan_wifi()` in the Python API, and the `scan` action of the box's `POST /wifi/command`, report each network's real signal strength. `iwlist` writes the unit after a space (`Signal level=-40 dBm`), so every network read as strength 50 and the list was not sorted by signal. A relative level such as `60/100` is read too. The `nmcli` fallback asks for named terse fields instead of splitting its default table on whitespace, which put the rate, the in-use marker or part of an SSID with spaces in the wrong field. `lager wifi access-points` scans on the box host and is not affected.

### Security

- `POST /supply/command` and the supply TUI's `supply_command` Socket.IO event refuse a NaN or infinite `value`, `ocp` or `ovp` with an error. A NaN setpoint compared false against every hardware limit, so it skipped the limit check and reached the instrument.

- `POST /unlock` takes only JSON `true` or `false` for `force` and answers 400 for anything else. The box read any truthy value as force, so the string `"false"` released another user's lock.

- **The box `/download-file` endpoints judge a file by where it really is.** A symlink inside an allowed download root that points outside it is refused with a 403. An allowed root that is itself a symlink, for example one another account on the box created first under `/tmp`, is no longer trusted. The same check guards the files a run record keeps.

- **The box oscilloscope daemon builds with serde_json 1.0.157.** Version 1.0.154 has two advisories: parsing a `Value` from untrusted input can overflow the stack (RUSTSEC-2026-0650), and deserializing a `RawValue` from a map skips JSON validation (RUSTSEC-2026-0649).

## [0.68.0] - 2026-12-02

### Added

- **`lager --output json` and `LAGER_OUTPUT=json` select JSON output.** A
  command prints its result as one JSON object on stdout. A failure prints one
  JSON error envelope on stderr, with `code`, `exit_code`, `problem`, `cause`,
  and `fixes`, so a script or an AI agent can act on it. Text output is
  unchanged.

- **`LAGER_NONINTERACTIVE=1` stops every confirmation prompt.** A command that
  needs a confirmation exits with code 8 and tells you to re-run with `--yes`.
  JSON mode does the same, so a prompt can never corrupt JSON output. A
  command that asks for a value, not a yes or no, exits 2 and tells you to
  give the value as an option.

- **More commands print JSON with `--json`.** `lager hello`, `lager boxes`,
  `lager instruments`, `lager nets`, `lager supply <net> state`,
  `lager battery <net> state`, `lager debug <net> status`, and
  `lager defaults` now take `--json`. `lager nets --json` includes the
  metadata of each net, such as `purpose`, `dut_connection`, and
  `test_hints`. Every existing `--json` flag also follows `--output json` and
  `LAGER_OUTPUT`. The global mode never approves `lager debug erase`.

- **A net command that fails on the box is a JSON error envelope too.** With
  `--output json`, `LAGER_OUTPUT=json`, or the command's own `--json` flag, an
  instrument the box cannot open, a value it rejects, or a box that does not
  answer prints the envelope on stderr instead of a plain `Error:` line. The
  exit code names the failure: 3 for a net the box does not have, 2 for a
  value or action it rejects, 9 for a role the box image does not support, 4
  for a box that cannot be reached, and 5 for a timeout. Text output is
  unchanged.

- **Warnings are JSON lines in JSON mode.** A warning that does not stop the
  command (an older box version, a box that did not answer the lock request
  or the net list, a note from the instrument) prints as one
  `{"warning": {"message", "fixes"}}` line on stderr instead of text.

- **A net command result is JSON in JSON mode.** Commands that printed
  `[OK] <message>`, such as `lager scope <net> acquire` and the other scope
  settings, print the box's result as one JSON object instead.

- **`LAGER_READ_ONLY=1` runs only the commands that read.** Any other command,
  including `lager python`, exits 10 (`read_only`) before it does anything, so
  an AI agent session cannot change the bench. `lager supply <net> voltage`
  with no value still reads, and `lager uart` is refused only with `--send`,
  `--interactive`, or `--force`.

- **More set-or-read commands count as reads under `LAGER_READ_ONLY=1`.**
  `lager dac <net>`, the `lager battery` settings (`soc`, `voc`, `mode`,
  `model`, `capacity`, `current-limit`, `ocp`, `ovp`, `batt-full`,
  `batt-empty`), `lager eload <net> cc|cv|cr|cp`, and `lager scope <net>
  acquire|roll|trigger holdoff` now run when no value is given, because they
  only read. `lager solar` stays refused: the box turns the simulator on even
  to read it.

- **`lager agent` gives an AI coding agent a guide to the CLI.**
  `lager agent install` writes a skill for Claude Code. `--target codex` writes
  a block in `AGENTS.md`, and `--target cursor` writes a Cursor rule. The guide
  tells the agent to name the box, use JSON, and set a time limit on each
  stream. It also gives the safety class of each command, and tells the agent
  to ask a human before it changes the bench. `lager agent guide` prints the
  guide for any agent. The guide is part of the CLI, so it agrees with the
  installed version. A file that you edited is kept unless you use `--force`.

- **`lager agent install --target claude` also writes the short rules to
  `CLAUDE.md`** (`.claude/CLAUDE.md` in a project, `~/.claude/CLAUDE.md` for
  the user). Claude Code reads that file in every session; it loads a skill
  only when the model chooses to. The block in `CLAUDE.md` and `AGENTS.md`
  now says to ask before USB power even when asked, that a step another step
  needs has its own approval, and to stop when no net has the role a request
  needs.

- **`--help` shows each command's safety class.** It ends with a line such as
  "Safety: actuate. It can change an instrument or the DUT; an agent asks the
  human first.", plus the command's note, so an agent that reads `--help`
  sees the class without the skill.

- **`lager uart` can stop on its own.** `--duration`, `--until REGEX`, and
  `--max-bytes` end a read, so a script or an AI agent gets its prompt back.
  `--send TEXT` writes one line before the read. When `--until` finds no match
  in the `--duration` time, the command exits 5. `lager debug <net> gdbserver
  --rtt --duration S` stops the RTT stream after S seconds.

- **`lager ble-sniffer <net> scan` lists the devices that advertise.** The sniffer listens for
  `--duration` seconds (default 5) and writes no pcap. The command prints one row per device:
  address, address type, name, mean RSSI, the advertising PDU types, and the decoded
  advertising data (flags, TX power, appearance, service UUIDs, service data and manufacturer
  IDs). `--json` adds the raw payloads. A script uses
  `Net.get(name, type=NetType.BleSniffer).scan()`.

- **`lager ble-sniffer <net> rssi` measures the RSSI of each advertising device.** It prints
  packets, mean, minimum and maximum RSSI in dBm for each device, and the mean on channels 37,
  38 and 39. `--address` limits either command to one device, and `--channel` to one or two of
  the advertising channels. A script uses `.rssi()`. The Lager Box must run this version too
  for both commands.

- **FTDI gpio nets can declare the level they power up at.** `lager nets
  set-power-up` and `nets add --power-up` now accept FT232H, FT2232H and
  FT4232H nets on pins AD0-AD7. The part stores nothing, so `lager nets
  apply-power-up` keeps the levels on the box and drives them now. After a
  power cycle, the box drives each declared level, not the last `lager gpo`
  level, as soon as the part is back on USB, and `apply-power-up --check`
  fails if the box is not watching for it. Until then the pins read HIGH, so
  fit a pull-down to any line that switches a load.

- A Mac Box drives Rigol oscilloscopes and logic analyzers on USB: captures, measurements, triggers and logic channels, through the scope daemon the installer builds. An MSO5000's HDMI live view is not available on a Mac yet. Not yet tested on hardware.

- A Mac Box streams webcams: `lager webcam` start, stop, url and snapshot, the web UI and a script's webcam net work, with the stream run by the host agent and listening on the Mac only for a local Box. A net finds its camera by the address a Linux Box saves, and the Mac's built-in camera by `avfoundation:<ID>`. Camera controls are not available on a Mac.

- A Mac Box runs `lager ble` and `lager blufi` on the Mac's Bluetooth, through the host agent. macOS shows no Bluetooth addresses, so a device is addressed by the UUID `lager ble scan` lists on that Mac; a `XX:XX:XX:XX:XX:XX` address is refused with that reason. Pairing on request is not available on a Mac: macOS pairs a device itself.

### Changed

- **Exit codes now tell you why a command failed.** A missing box or net exits
  3, an unreachable box 4, a timeout 5, and a box locked by someone else 6. A
  usage error or no selected box exits 2. Before, all of these exited 1.
  Scripts that test for exit code 1 must accept the new codes. The table is in
  the CLI overview.

- **A declined confirmation now exits 7, not 0.** This applies to `lager
  supply`, `lager battery`, `lager arm`, and `lager debug erase` and `memrd`.
  A confirmation that gets no answer because stdin closed now exits 8, not 1.

- **`lager` with no command and no terminal shows help.** Before, it started
  the interactive terminal, which waits for input that a script never sends.

### Fixed

- **`lager dac` value errors exit 2.** A value out of range or not a number
  exits 2 (`usage`) with the error envelope in JSON mode, before the box is
  contacted. A negative value, such as `lager dac dac1 -0.5`, is read as the
  voltage instead of an unknown option.

- **A net command fails fast when the box does not accept a connection.** It
  exits 4 at the lock request, with `lager hello` as the fix, instead of
  also waiting on the net list and its own request. The error envelope for an
  unreachable box or a missing net now lists a command to run next.

- An FTDI gpio channel whose outputs could not be restored after a power cycle,
  because another process held it, was marked as set up anyway. Every later
  command then skipped the restore and left its pins floating HIGH. The open
  now fails, so the next one restores the outputs.

### Security

- Viewer links for access-gated boxes (`lager webcam start`, `url` and `start-all`, `lager scope NET stream start` and `stream web`) carry the sign-in token only when the output goes to a terminal. Piped output, JSON output and `LAGER_NONINTERACTIVE=1` get the link without the token, so the token stays out of CI logs and AI agent transcripts. `--open`, now also on `webcam url` and `webcam start-all`, opens the browser with the signed-in link.

## [0.67.0] - 2026-11-30

### Added

- **`lager install --version <branch>` works on a Mac.** A branch or a full
  commit SHA is downloaded and its Box code runs on the published image of the
  release it is based on; a release installs as before. A `--version` named on
  the command line is now installed even when the CLI runs from a checkout.

- **OpenOCD debug probes work on a Mac Box.** `lager install` and `lager update`
  install OpenOCD with Homebrew (`open-ocd`) and report it as "OpenOCD debugging".
  A debug net with an OpenOCD probe runs as on a Linux Box. Not yet tested with a
  probe; FTDI-based probes can be held by macOS's own FTDI serial driver.

- **`/dev/serial/by-id` nets work on a Mac Box.** A net saved on a Linux Box
  with a `/dev/serial/by-id/...` port opens unchanged on a Mac. The Mac also has
  `/dev/serial/by-path/platform-macos-...` names of its own. A by-path name
  saved on a Linux Box names that machine's USB socket, so it is refused on a
  Mac with an error that says to use the by-id name instead.

- **Serial-port supplies and the DexArm work on a Mac Box.** Rigol DP700 and EA
  PSB nets (`lager supply`, and the EA as a solar simulator) and DexArm nets
  (`lager arm`) open their port on a Mac as they do on a Linux Box, including a
  saved `serial://`, `/dev/ttyUSB0` or `/dev/ttyACM0` address. The host agent
  opens the Mac port behind each Linux port name.

### Changed

- **On a Mac Box, a debug probe's GDB server accepts connections from that Mac
  only.** J-Link and OpenOCD GDB servers there listen on 127.0.0.1, as the host
  agent does, instead of on every interface; run `gdb` on the Mac. A Box installed
  on another Mac with `lager install --ip` is unchanged, and so is a Linux Box.

- **`POST /nets/power-up` reports how each device holds its levels.** Every
  device entry, and so `lager nets apply-power-up --json`, now carries
  `backend` (`labjack`), `storage` (`flash`: the instrument applies the level
  itself as it boots) and `coverage` (what covers the pin before then). This
  prepares power-up levels for instruments that keep no boot state.

### Fixed

- An FTDI part (FT232H, FT2232H, FT4232H) that is plugged back in can be opened
  again at once where libusb follows hotplug itself, as on a macOS Box. The first
  `lager gpi`, `gpo`, `i2c` or `spi` call used to fail with "No such device",
  or keep failing if a call ran while the part was unplugged, because pyftdi
  still listed the old device. A Linux Box is unchanged.

- A LabJack U3 that is unplugged and plugged back in is found again without a manual restart. When the kernel lists the U3 on its port but the Box's hardware service cannot see it, the service now restarts itself and the request answers "restarting"; the next `lager gpi`, `gpo`, `adc` or `dac` call on the net works. A U3 that another process holds, a LabJack T7, and a macOS Box are unchanged.

- On a macOS Box, the host agent's debug flash call now accepts only the firmware and `flash_address`, and refuses an unsupported firmware type before it writes a temporary file. The temporary file's name takes its suffix from the supported types (`.hex`, `.bin`, `.elf`), never from the request. `lager debug <net> flash` and `DebugNet.flash()` are unchanged.

- **On a Mac Box, a `lager python` script reaches every net on a shared
  instrument.** GPIO, ADC, DAC, SPI and I2C nets saved with the same address
  (several pins of one FTDI or LabJack) were all driven and read through
  whichever of those nets the host agent opened first. Each now reaches its
  own pin, as `lager gpo`, `lager adc` and the other commands already did.

- On a Mac Box, `lager nets state` no longer reports a net with a `/dev/ttyUSB*`
  or `/dev/ttyACM*` address as "not connected" while its adapter is plugged in.

- **A Mac Box install sets up PicoScope after its app was deleted.** Homebrew
  can keep its record of the PicoScope cask after the app is gone. `lager
  install` now reinstalls the cask in that case.

- **A PicoScope scanned right after it is plugged in no longer lists two
  channels on a four-channel unit.** The scope daemon takes a few seconds to
  open a unit, and a scan in that gap (`lager instruments`, or the `lager nets`
  TUI, which scans once at launch) fell back to the two-channel default. The
  scan now waits up to 8 s for the daemon to finish opening it. A scope the
  daemon cannot open is waited on once a minute, and a box with no PicoScope
  or no daemon is not waited on at all.

- **`lager nets tui` can make FTDI GPIO, I2C and SPI nets on channels B-D.** On
  an FT2232H or FT4232H, the Add list now shows each pin once per FTDI channel.
  GPIO rows run from `A:0` to `D:7` on an FT4232H. I2C and SPI rows are on A
  and B only. The TUI saves the channel as `params.interface`, the record
  `lager nets add --interface` makes. Before, every net the TUI made was on
  channel A, and a saved net hid its pin on every other channel. The Net
  Manager now lists these nets with their channel (`C:1`). A net saved without
  an interface counts as channel A. FT232H nets are unchanged.

## [0.66.0] - 2026-11-24

### Added

- **A Lager Box can run on an Apple silicon Mac.** `lager install` with no
  `--ip` installs a Box on the Mac it runs on, and `lager install --ip <mac>`
  installs one on another Mac. A host agent owns the USB instruments, and the
  Box container asks it for each one. The agent listens on this Mac only and
  answers only the Box container. A Box on another Mac is open to that Mac's
  network, with no firewall. See the "Setting Up a Lager Box on a Mac" page.

- **The Mac installer sets up the vendor libraries.** It installs LabJack LJM
  (no admin rights needed), libusb, Rust, SEGGER J-Link, PicoScope 7 and the ARM
  GDB, and reports each one it cannot set up as "Not set up". `--skip-jlink`
  leaves out J-Link and the ARM GDB; `--skip-picoscope` leaves out PicoScope 7
  and the scope daemon.

- **`lager update` and `lager uninstall` work on a Mac Box.** With no `--box` or
  `--ip` on a Mac, they act on the Box on that Mac. An update leaves out what the
  install left out with `--skip-jlink` or `--skip-picoscope`.

- **`lager defaults add --energy-net`, `--i2c-net` and `--spi-net`.** `lager
  energy`, `lager i2c` and `lager spi` already fell back to a default net, but no
  option could set one. Each has a matching `lager defaults delete` subcommand.

- **LabJack gpio nets can declare the level they power up at.** A LabJack
  powers up with every pin as a pulled-up input, so a load on a gpio net saw
  HIGH after a power cycle until lager next drove the pin.
  `lager nets set-power-up NET... low|high|none` records a level on T7 and U3
  nets, as do `nets add --power-up` and an `add-batch` `power_up` key.
  `lager nets apply-power-up` writes each LabJack's boot configuration from its
  nets, writing flash only when a level changed, and `--check` fails in CI when
  one drifts.

### Changed

- **Behavior change: a LabJack T7 opens over USB.** It opened with `ANY`, and an
  unplugged T7 then searched the network and held the device lock for minutes.
  A T7 that is not on USB now fails in seconds with "not found on USB". A Box
  whose T7 is reached over Ethernet needs `lager box-config env set
  LAGER_LABJACK_CONNECTION=ANY`, then `lager box-config apply`.

- **User scripts no longer get `PIGPIO_ADDR`.** The box no longer looks for a
  pigpio container. A value that the caller passes with `--env` still reaches
  the script.

- **`lager install` with no target installs on this machine.** On Linux it
  connects to 127.0.0.1 over SSH. Before, it stopped with "Either --box or --ip
  is required". `lager uninstall` with no target still stops with that error
  everywhere except on a Mac; pass `--ip 127.0.0.1` to uninstall this machine.

- **`lager install --ip` checks for a terminal before it deploys.** When the box
  needs a sudo password and stdin is not a terminal, it stops before it changes
  the box.

- **Behavior change: `lager i2c` addresses and `lager spi --fill` read a bare
  number as decimal.** Hex now needs a `0x` prefix. Before, a value of one or
  two hex-valid digits was read as hex, so `--address 72` reached 0x72 and
  `--fill 10` sent 0x10, while the help and error text said decimal. Bare hex
  digits such as `1a` are refused. Scripts that pass `--address 48` meaning
  0x48 must change to `--address 0x48`. The rule applies to `--address`,
  `scan --start/--end` and `--fill`.

- **`lager spi write` and `lager spi transfer --data` split a run of hex by the
  net's word size.** Without `--word-size`, `0x9f01020304` is now five bytes on
  a net whose saved word size is 8 (the default), instead of one 40-bit word
  that the box refused. On a net configured with `--word-size 16` or `32`, a
  run of hex is still one word, checked against that width before it is sent.
  The saved size is used only for parsing.

- **`lager watt` prints readings with SI prefixes.** A 52 uW reading prints as
  `52.340 µW` instead of `5.234e-05 W`, the same format as `lager energy`.
  `--json` still reports base units.

- **No-op options are hidden from `--help`.** `lager i2c write --format`,
  `lager devenv delete --devenv` and `lager gpo --hold` did nothing. Scripts that
  pass them still run.

- **`lager battery disable` asks with a default of no,** the same as `enable`.
  Pressing Enter at the prompt no longer turns the output off.

### Fixed

- **`lager debug` memory reads of 16 KiB and more work.** J-Link Commander
  reads counts as hex, and lager sent them in decimal. Reads are now split at
  0x4000 items.

- **Firmware runs after `lager debug <net> flash` on a non-DA1469x J-Link
  target.** The core stayed halted until a reset. With `--halt`, the core stays
  halted and the new firmware does not run.

- **`lager nets state` shows why a LabJack net is unreadable.** It names the
  driver's error (LJM missing, T7 not found on USB) instead of "no value from
  instrument".

- **`lager uninstall` exits 1 when a step failed.** It exited 0, said that
  lock.json was cleared, and deleted the saved box. It now keeps the saved box,
  so the uninstall can run again by name.

- **Install and update no longer warn "Could not create /usr/bin/dfu-util" or
  `/usr/bin/lsusb`.** `start_box.sh` took an existing file mount for a missing
  directory.

- **`lager battery <net> ocp` accepts 6.1 A on a Keithley 2281S.** That is the
  value the instrument reports, so a value read back can be written again.

- **`lager webcam stop` signals only its own stream.** After an update, a saved
  pid could name another process, and `webcam start` could answer "already
  running" for a stream that was gone.

- **`lager nets add --jlink-script` and `--openocd-config` refuse a file that is
  already base64.** A copy of the `saved_nets.json` field was encoded twice, and
  J-Link dropped it without an error.

- **Turning off supply protection from a script acts on the net's own output.**
  `disable_ocp()`, `disable_ovp()` and `get_monitor_state()` on a supply net
  called with no channel used to send a channel-less command, which a
  multi-output supply (Rigol DP800, Keysight E36000) applies to the output
  selected on its front panel. They now act on the net's channel. (#846)

- **EA supply nets work through `Net.get`.** `set_voltage`, `set_current`,
  `set_ovp`, `set_ocp`, the protection reads and clears, `enable` and `disable`
  called driver methods that do not exist and failed with "Function not found".
  The state, measurement and trip reads also failed, or read as zero. Sink,
  power-protection and PV-simulation calls now refuse with a clear error; use a
  solar net for PV simulation. (#843)

- **Supply, battery and electronic load getters return their value to scripts.**
  `state()` and `get_full_state()` on a supply net, the battery `mode()`,
  `soc()`, `voc()`, `voltage_full()`, `voltage_empty()`, `capacity()`,
  `current_limit()`, `ovp()`, `ocp()`, `model()` and `print_state()` reads, and
  the electronic load's `print_state()` printed into the box's service log and
  returned `None` to a `Net.get` caller. They now return the reading (a dict for
  the state reports), and a failed battery read returns `None`, not `0`. (#845)

- **`lager i2c write`, `lager i2c transfer` and `lager spi transfer` refuse
  inline data together with `--data-file`.** Before, the inline data was sent
  and the file was ignored without a message. The command now exits with a
  usage error naming both options.

- **Per-call I2C and SPI `overrides` now apply to that one call only.** An
  `overrides` dict passed to an I2C `read`, `write`, `write_read` or `scan`, or
  to an SPI `read`, `read_write` or `transfer`, used to stay on the net's driver
  for the rest of the script. The driver now returns to its configured settings
  after the call, an I2C `pull_ups`-only override no longer resets the bus to
  100 kHz, and `SPINet` hex output is padded to the word size set by `config()`.

- **BLE `Central.connect()` and `Central.pair()` return the `Client`.** They
  returned Bleak's bool and dropped the client, so a script could not use or
  close the connection. `Client.start_notify(max_messages=N)` now returns when
  the Nth notification arrives; it used to wait for one more, and timed out (or
  hung with no timeout) when exactly N arrived.

- **A `ble-sniffer` capture that loses its dongle right after it starts is
  reported as a failed job.** The capture start request could instead answer
  with the "stopped answering" error, depending on timing, while the packets
  recorded before the loss were still saved. Now the request returns the job,
  and the job reports the failure and the saved file.

- **Rigol MSO5000 scope nets have the sample cursors, `get_sample_rate()` and
  `capabilities()`.** On a Rigol `Net.get` net, `set_cursors`, `get_cursors`,
  `clear_cursors`, `measure_cursors`, `get_sample_rate` and `capabilities` failed
  with "Function not found". They now use the same box driver as `lager scope`,
  so a script and the CLI read the same cursors.

- **Solar nets work through `Net.get`.** `Net.get(name, type=NetType.Solar)`
  returns a solar net with `enable()`, `disable()`, `irradiance()`,
  `resistance()`, `mpp_current()`, `mpp_voltage()`, `voc()` and `temperature()`,
  which return numbers. Before, no `NetType` matched the `solar` role.

- **`Net.get(name, type=NetType.Waveform)` says that no driver backs the type.**
  It raises `NotImplementedError` and names `NetType.Analog` for a scope
  channel, instead of failing with "Invalid mapper type rigol_mso5000".

- **Olimex JTAG probes are listed and open on the box.** The ARM-USB-OCD-H,
  ARM-USB-TINY-H, ARM-USB-OCD and ARM-USB-TINY use Olimex's own USB vendor ID,
  which the box scanner and its udev rules did not include, so `lager nets add`
  never saw them and OpenOCD could not open them. Each model now gets its own
  stock OpenOCD interface config; before, every Olimex probe got the OCD-H one.
  (#850)

- **OpenOCD debug nets no longer load target configs the box's OpenOCD lacks.**
  Every `MIMXRT` device got `target/imxrt500.cfg`, and STM32C0, nRF53, nRF54,
  nRF91, RP2350, LPC54xxx and LPC55xx devices got configs that OpenOCD 0.12
  does not ship, so the start failed inside OpenOCD; an ESP32-C3 or C6 got the
  plain ESP32 config. These devices now stop before OpenOCD starts, with a
  message to attach a config with `lager nets set-script`. (#850)

- **`DebugNet.disconnect()` returns the same status dict on OpenOCD as on
  J-Link.** It returned `None` on an OpenOCD probe. (#850)

- **`lager nets add` refuses `--jlink-script` together with
  `--openocd-config`.** It saved both on one net, which `set-script` does not
  allow. (#850)

- **A missing robot arm raises `DeviceNotFoundError`.** `get_arm_device` and
  the Dexarm constructor raised a plain `RuntimeError`, so the documented
  `lager.automation.arm.DeviceNotFoundError` was never raised. The new error is
  still a `RuntimeError`. (#851)

- **A default watt meter net is used by `lager watt`.** `lager defaults add
  --watt-meter-net` saved a key that `lager watt` did not read. `lager watt` now
  reads it, and still reads the older `net_watt` key when it is the only one set.

- **`lager dac 3.3` and `lager gpo high` use the default net.** With a default
  DAC or GPIO net set, the value was taken as a net name and the command failed.
  A lone value is now read as the value, unless a net of that type has that name.

- **`lager boxes add-all` asks before it changes a saved box.** A box whose IP
  changed was overwritten without a prompt, and a new box could share an IP with
  a saved one. Both now need a confirm or `--yes`, the box that had the IP is
  replaced, and a saved user and version are kept.

- **`lager battery current-limit` refuses a value below 1 mA,** which the box
  rejects, instead of sending it.

- **`lager logs clean --older-than N` removes logs older than N x 24 hours.** It
  counted whole days, so `--older-than 1` kept files up to 48 hours old.

- **`lager box-config apply`, `restart`, `repair` and the automatic rollback
  run the deployed `start_box.sh`.** A git update that does not flatten the
  box checkout leaves the current tree under `~/box/box` and an older copy of
  the script at `~/box`, and these commands ran the older copy. They now use
  `~/box/box/start_box.sh` when it and its `lager/` tree are present, and
  run the script with `bash`, so a copy checked out without the executable
  bit still starts.

- **`lager box-config apply`, `restart`, `repair` and the automatic rollback
  no longer rebuild an image that is already current.** They reuse the
  `lager` image when the box's code matches the build recorded by the last
  `lager install` or `lager update`, and say so; otherwise they build as
  before. This saves about a minute per bounce, and keeps a cold build from
  running past the bounce's SSH timeout.

## [0.65.0] - 2026-11-19

### Added

- **A `ble-sniffer` net captures Bluetooth LE radio traffic to pcap.**
  `lager ble-sniffer <net> capture --duration 10 --out cap.pcap` records what an
  nRF52840 Dongle running Nordic's nRF Sniffer firmware hears, optionally
  following one device, and downloads the file; scripts use
  `Net.get(name, type=NetType.BleSniffer).capture()`. The box speaks the
  sniffer's serial protocol itself, so nothing is installed on the box host;
  only the dongle needs Nordic's firmware.

### Changed

- **`lager ssh` locks the box for the length of the session.** An interactive
  shell or a one-shot remote command takes an ephemeral lock and releases it
  when the session ends. While it is held, other users' lager commands that
  change the box are refused. A box without the lock API still connects, with a
  warning, and `LAGER_AUTO_LOCK_DISABLE=1` connects without taking the lock.

### Fixed

- **`lager scope NET cursor time` and `cursor volts` accept negative values.** A
  negative first or second value no longer needs a `--` separator.

## [0.64.0] - 2026-11-13

### Fixed

- **A gateway's "lager does not answer" now says to retry first.** When a
  gateway answers `502` with `X-Gateway-Error: upstream_unavailable`, the CLI
  now says the box service may be restarting and suggests retrying in a few
  seconds. It suggests `lager update` or `lager install` only if the failure
  persists. A box service restarts itself in about 4 s to recover a USB
  device, and the old message sent people to rebuild a box that would have
  answered the next request.

- **A `/usb/command` that restarts the service keeps the reason why.** When a
  hub that would not open triggers the self-restart, the `503 restarting`
  answer now carries the same `reason_code` and `reason_detail` as the `404`
  answer, so a client can still report why the hub would not open.

- **FTDI GPIO outputs hold their level after the process that set them
  exits.** A level set from a `lager python` script, or by `lager gpo` before
  the next script started, used to fall back to HIGH on every pin of the
  channel, because each open and close reset the channel. The driver no
  longer resets a GPIO channel, `lager gpi`, `lager nets state` and
  `Net.input()` read output pins from the pin register, and two nets on one
  channel no longer change each other's direction. The output cache moved to
  `/etc/lager/ftdi_gpio_cache.json` so levels survive a box reboot, and the
  serial tty of an FTDI channel used for GPIO stays detached until the part is
  re-plugged.

- **FTDI GPIO, I2C and SPI nets work again after the part is re-plugged.**
  After an FTDI part re-enumerated (a `lager usb <net> cycle`, a power cut, a
  cable pull), `lager gpo`, `lager gpi`, `lager i2c`, `lager spi` and
  `lager nets state` failed (`[Errno 19] No such device`, `No USB device with
  S/N ...`) until `lager box-config restart`, because the box service's USB
  device list never saw the part come back. When an open fails and that list
  is out of date, the drivers now refresh it and open once more.

## [0.63.0] - 2026-11-10

### Added

- **`lager lease` runs a command on any available box from a pool.**
  `lager lease --pool <name> -- <command>` asks a lease server for a box that
  agrees with the requirements of the pool, runs the command with `LAGER_BOX`
  set to that box, renews the lease while the command runs, and releases the
  box when the command stops. It exits with the status of the command, or 75
  when no box is available.

- **The box HTTP API can hold one BLE GATT connection open across many
  requests.** New `session_*` actions on `/ble/command` open a session, then
  read, write, pair and collect notifications on the same link, and close it.
  A box holds one session at a time. While it is open, other BLE and BluFi
  requests get a 409. The box closes a session after 60 s with no requests or
  at its lifetime limit (300 s by default), and `/status` reports
  `bleSession`. The Rust crate `lager-net` wraps it as `BleSession`.

### Fixed

- **BLE connects to a device that the box already knows.** A second `info`,
  `read`, `write`, `notify` or `pair` to the same device could fail with
  "Device … was not found", because BlueZ does not announce a device that it
  already holds. The box now connects through BlueZ's record of the device.

- **DA1469x flashing no longer resets the chip while the flash loader
  starts.** A halt that came while the bootloader ran on its PLL clock left the
  loader on a clock it does not set up. The box now switches the chip back to
  its crystal clock first, and retries the start if the chip resets during
  it.

- **`lager whoami` no longer calls a session active when it cannot renew.**
  It used to report `active (renews automatically)` for any session with a
  stored refresh cookie, even after the auth server had ended the session.
  A gated box then asked for `lager login` while `whoami` said all was well.
  Now, when the access token has expired, `whoami` tries the renewal that
  every command uses. A renewal reads as `active`. A refusal reads as
  `expired`, with the `lager login <url>` to run. When the auth server gives
  no answer, `whoami` says that it could not check.

## [0.62.0] - 2026-11-02

### Added

- **`lager update --fork` and `lager install --fork` deploy box code from a
  GitHub fork.** Testing box changes used to require pushing a branch to
  `lagerdata/lager`, which needs write access to the repository. Now push to
  your own public fork and run
  `lager update --box <box> --fork <owner>/<repo> --version <branch>`.
  `--version` is required with `--fork`. A fork deploy always builds on the box,
  because pre-built images exist only for lagerdata release tags. The box keeps
  `lagerdata/lager` as `origin`, the fork's tags never replace release tags, and
  `lager hello` marks the box as a fork build. The next update without `--fork`
  returns the box to `lagerdata/lager`.

- **The box HTTP API can do four more things the Python API could.** Each one
  has a `/status` capability, or a response field, so a client can tell an older
  box from one that refuses. None of them has a `lager` command yet, and none
  has run on real instruments:
  - **`enable` and `disable` on an e-load net** switch its input through
    `/net/command` (`eloadInputSwitch`).
  - **`set_esr` on `/battery/command`** sets the series-resistance offset, and
    with no value reads it. The answer is the instrument's, in `value`, because
    it can clamp (`batteryEsr`).
  - **`disable_ocp` and `disable_ovp` on `/supply/command`** turn a supply's
    protection off, and setting a limit turns it back on (`supplyProtectionOff`).
    The Rigol DP700 and DP800 and the Keysight E36200 can do this. The EA, the
    Keithley 2281S and the Keysight E36300 say they cannot.
  - **`recover` on `/usb/command`** answers with the `ports` it re-powered, when
    the hub's driver reports them.
- **A net with a safety ceiling refuses to turn off the protection behind it.**
  With `max_voltage` set, OVP stays on, and with `max_current` set, OCP stays on.
  The interlock checks this in the hardware service, so it also covers a script
  that calls the driver's own `disable_*_protection` methods through it.
- **The box's WiFi, BLE and BluFi endpoints can do what the Python API could.**
  Each new action has a `/status` capability so a client can tell an older box.
  None has a `lager` command yet, and none has run on real hardware:
  - **`disconnect` on `/wifi/command`** takes the box's wlan interface down
    (`wifiDisconnect`). It stays down until a `connect` or a host reboot, so a
    box reached over that interface goes offline.
  - **`read`, `write`, `notify` and `pair` on `/ble/command`** work on one GATT
    characteristic, by UUID or handle, with data as hex (`bleGatt`). Each call
    connects and disconnects on its own; `notify` collects up to `max_messages`
    for at most `duration` seconds.
  - **`set_mode` on `/blufi/command`** sets an ESP32's op mode and answers with
    the mode the device reports (`blufiDeviceMode`).
  - **`custom_data` on `/blufi/command`** sends bytes to the device and, with
    `reply_timeout`, returns what it sends back (`blufiCustomData`).
- **Any USB video class camera can be a webcam net.** Cameras no longer need to be on a list:
  one Lager has no name for appears in `lager instruments` as `UVC_Camera` with its product
  name, including a box's built-in camera. HDMI capture cards stay out. `lager nets add` needs
  this CLI version or later to accept `UVC_Camera`; `lager nets add-all` and the nets TUI accept
  it from older CLIs.
- **Siglent SPD1168X supplies are supported.** It is a single-channel
  `power-supply` net for `lager supply`. `lager instruments` and `lager nets
  add-all` detect it over USB (`f4ec:1410`); over LAN, create the net with
  `lager nets add-batch`, `"instrument": "Siglent_SPD1168X"` and a
  `TCPIP::<ip>::INSTR` address. It has no OVP/OCP, so `--ovp`/`--ocp` and
  `clear-ovp`/`clear-ocp` return an error. Its measured values update about
  every 0.35 s, so a reading taken sooner after a setpoint change shows the
  old value.
- **Bench multimeters are supported, starting with the Siglent SDM3065X.** A new
  `dmm` net role and `lager dmm NET [FUNCTION]` take one reading of DC/AC volts or
  current, 2- or 4-wire resistance, continuity, diode, frequency, period,
  capacitance or temperature, with optional `--range`, `--nplc` and `--sensor`;
  Python scripts use `Net.get(name, NetType.DMM).measure(...)`.
- **Rigol DS1000Z-series scopes (DS1054Z, DS1074Z, DS1104Z) work as scope nets.**
  The scope daemon reads the model from `*IDN?` and drives a DS1000Z over SCPI
  alone, with its live view read from the on-screen record; `lager instruments`
  lists it (`1ab1:04ce`) and `lager scope` controls it. Verified on a DS1054Z
  (firmware 00.04.05.SP2), including recovery after the daemon is killed.

### Changed

- **The first update to 0.62.0 downloads the whole box image.** The box image
  moves to a new Python base image, so every layer changes. Expect a download
  of about 1 GB per box.

### Fixed

- **`lager python` shows why a box refused a run.** For an HTTP error the CLI now prints the box's own
  reason in place of its generic hint, so a box in collected run-record mode that cannot record a run no
  longer reports only "Service unavailable (HTTP 503) ... Try again later". The box's message names the
  cause and the fix, and the box now repairs a `/etc/lager/run_records` it does not own when it starts.
- **Webcam nets keep their camera when `/dev/video*` numbers change.** A net opened the number
  saved with it, so a different plug-in order could start the wrong camera. It now finds its
  camera from its address each time, and reports a missing camera instead of opening another.
- **Two identical cameras can both be webcam nets.** A camera with no serial, or one sharing its
  serial with another on the box, is now addressed by its USB port, as `usb-port:1-1.4`, and its
  net follows the port. Two of these used to share an address, so `lager nets add` refused both.
  A camera that was on a list but had no video node is no longer offered as a net.
- **`/debug/connect` starts the probe with the `transport` you ask for.** It
  takes `SWD` or `JTAG`, as `DebugNet.connect(transport=...)` already did, and
  answers with the one it used; before, it started both J-Link and OpenOCD with
  SWD whatever the request said. A net with its own OpenOCD config keeps the
  config's transport. The debug service's `/health` lists `connect_transport`.
- **`lager nets add-all` no longer gives a scope's instrument net and its
  channel 1 net the same name.** Both were `scope1`. The `scope` net is now
  named `oscilloscope1` and the channels keep `scope1` to `scope4`, and no new
  net reuses a name already saved on the box under another role.

## [0.61.0] - 2026-10-30

### Added

- **A gated box's gateway can see which command each request belongs to.**
  Requests that carry a `lager login` token now also send the command's name,
  such as `supply voltage`, never its arguments, with the CLI version and an
  id shared by every request one command makes. An access-control gateway can
  use them to report which commands its users run. A box that is not behind a
  gateway receives none of them. See §6.5 of the gateway auth contract.
- **Yepkit YKUSH3 hubs are supported.** `lager instruments` and `lager nets
  add-all` now detect the YKUSH3 (`04d8:f11b`). Its three USB ports are `usb`
  nets for `lager usb`, and its three GPIO pins are `gpio` nets for `lager gpi`
  and `lager gpo`; the pins' voltage level and whether a written level is held
  are not yet verified on hardware. The hub's switchable 5V output is not a net.
- **The IPEVO V4K PRO document camera (`1778:d00e`) is detected as a webcam.** `lager
  instruments` lists it and `lager nets add <name> webcam ...` accepts it. It reports no
  serial, so two on one box share an address.

### Fixed

- **The box image carries the license notices of uldaq and the LabJack Exodriver.** Both are
  MIT libraries built from source, and the image shipped neither notice. They are now at
  `/usr/share/licenses/lager/vendor/`, and the build fails if a new tag stops providing the
  text.
- **The bench suite's custom-binaries check reports what `lager binaries list` shows.** It
  piped the list into `grep -q`, so a listed binary could read as missing and one left behind
  by `lager binaries remove` as gone. It now reads the whole list before searching it, and a
  list that fails is reported as its own error.
- **The box's authorized_keys sync keeps running when the process that ran an
  install or update is stopped.** `start_box.sh` now starts its key-sync poller
  (`lager-ssh-sync`) in a session of its own, so signalling the caller's process
  group no longer stops it and leaves keys unsynced until the next install or
  update. Boxes without `setsid` start the poller as before.
- **`wait_for_level()` on a LabJack T7 GPIO net counts the stream setup against its
  timeout.** The timeout started only after the LabJack stream had started, so a call
  ran about 30 ms past it before stopping the stream. The call still stops the stream
  before it raises `TimeoutError`, which takes up to about 0.6 s on a T7 (#770).
- **The `/scope` page no longer calls a Rigol unplugged when only its capture card went.** It
  says the live view stopped because the capture card did, and once the scope opens again,
  either that the card is back or that it is still missing. The page also says when the box
  closes its connection, which it did silently after a long idle (#744).
- **`display zoom` magnifies a Rigol's trace on the `/scope` page.** Zoom was ignored on the
  min/max frames a Rigol sends; it now zooms inside them and shows the zoom bar (#747).
- **The `/scope` page draws a trace where the scope's own screen does.** A channel's hardware
  offset now moves its trace, so B at -4 V offset and 2 V/div sits two divisions low, as on the
  scope. The volts read off the trace are unchanged (#747).
- **A Rigol's side menu is looked for again a minute after a check found none.** A check could
  miss the menu while a measurement readout was on screen, and the menu then stayed over the
  right of the live view until a trace reached that edge (#782).
- **`lager debug flash` and `lager debug erase` with `--erase-start`/`--erase-size` no longer
  call an unreachable box too old.** When the box's `/health` timed out or failed, the command
  said the box needed 0.50.0 and told you to run `lager update`. It now retries `/health` twice,
  then says the box or its Stout gateway did not answer, and still sends nothing. The "requires
  box version 0.50.0" error appears only when the box answers without range support.
- **`lager diagnose` on a USB hub net reports an unreachable endpoint as unreachable.** A
  timeout or server error from `/diagnose/usbhub` was shown as "this box does not serve
  /diagnose/usbhub. Update the box". It now says the endpoint could not be reached, with the
  error.
- **`lager usb` on a YKUSH hub fails when a port does not switch.** The hub
  acknowledges a switch it ignores, such as on a YKUSH3 whose GPIO port control
  is enabled, and `enable`/`disable`/`toggle`/`cycle` reported success for a port
  that stayed as it was. The driver now reads the port back and says what
  happened.
- **`lager usb` says the box is restarting instead of "cannot reach box".**
  When a hub would not open after it re-enumerated, the box service exited
  mid-request to recover, and the command failed as if the box were offline.
  It now answers "restarting ... Retry in a few seconds" first.
- **A failed check in the deployment bench suite shows the error from the run
  that failed.** The suite re-ran a failed command to print its output, so a
  check that fails once and then succeeds, such as a BLE scan on a Bluetooth
  controller that resets itself after a fault, printed a clean second run under
  `[FAIL]`. It now runs each command once and prints that run's output. The BLE
  scan still prints only the device count, any error line and the exit status.
- **The scope daemon notices a PicoScope unplugged while it was idle.** The
  next command failed with a bare driver error, and the daemon kept treating the
  unit as open. When a 2000-series call fails and no PicoScope is left on the
  bus, the daemon now closes the unit and opens it again when it is back, as it
  does for one unplugged mid-capture (#798).
- **A PicoScope plugged back in gets its settings back.** Channel enables,
  volts/div, coupling, probe, timebase and trigger were reset to the driver's
  defaults, so a page that pressed Start drew nothing until a channel was turned
  on again. The same unit, by serial, now gets them back; a different unit starts
  from its defaults. A Rigol keeps the settings its own panel holds (#680).
- **`lager scope <net> status` and the scope page say "running" for a Rigol the
  daemon opens while it runs.** They said "stopped" after every daemon restart,
  power cycle or replug until Start was pressed (#743).
- **The scope page says when a scope net has no channel nets.** On a box whose
  only scope net is the whole instrument, the page acquired but every channel
  stayed off, and the reason appeared only when a channel was ticked. It now says
  so on opening, with the `lager nets add ... scope-channel` command for each
  channel (#797).
- **A command stopped with `kill` releases its box lock.** SIGTERM and SIGHUP
  ended the process without running the release, so a backgrounded
  `lager debug <net> gdbserver` that was killed left its lock held until the
  lock's TTL ran out. Commands that take the lock now release it and exit with
  the usual `128 + signal` status (#773).
- **`lager wifi status` and `lager wifi access-points` read the box host's
  Wi-Fi.** They ran inside the container, which cannot see the host's wireless
  interface, so `status` printed "Interface detection failed" and exited 0, and
  the scan failed on a missing `nmcli`. Both now run on the host over SSH.
  `status` reads the state and network from `networkctl`, `iw` or `nmcli`, and
  exits 1 when the box has no wireless interface. `access-points` scans the
  box's own wireless interface by default, not `wlan0`, and says why it cannot
  scan on a host without NetworkManager (#772).
- **A Rigol MSO5000 bus decoder is refused before anything is sent.** Creating
  a UART, I2C, SPI, CAN or FlexRay decoder failed with "Function not found",
  partway through setting up the scope. It now raises an error that says the
  scope does not decode buses through lager. The logic analyzer pages describe
  the pulse, UART and I2C trigger refusal the CLI gives today.
- **Python API calls on a multi-channel supply net act on that net's channel.**
  On a Rigol DP800 or Keysight E36000 with nets on more than one channel,
  `ovp()`, `ocp()`, `state()`, `clear_ovp()` and the other driver methods
  reached through `Net.get()` could act on whichever channel the box opened the
  instrument for first. `lager supply` was not affected (#731).
- **`lager supply` can set OVP and OCP back to a Rigol DP800's factory limits.**
  `--ovp`/`--ocp` and `lager supply <net> ovp|ocp` refused any limit above the
  channel's rated output, but a DP800 accepts and ships with protection limits up
  to 110% of the rating, so a lowered limit could not be restored. They are now
  bounded at 110%; voltage and current setpoints are still bounded by the rating
  (#732).
- **`lager scope <net> measure` prints a reading without float noise.** A Rigol's
  duty cycle printed as `49.986999999999995 %`; it now prints `49.987 %`. A
  Rigol's refusal of an averaging count no longer names 65536 captures, which the
  CLI does not accept (#784).
- **The scope page's stream request no longer returns paths on the box.** When a
  scope's daemon does not start or does not answer, the reply names the net and
  says the reason is in the box's log (#707).
- **`lager scope <net> cursor move-a` and `move-b` move from where the cursor
  is.** On a Rigol each CLI call started from the centre of the grid, so
  `set-a --x -200` then `move-a --x 50` put A at +50 instead of -150. A move now
  reads the cursor's position from the scope first (#747).
- **The scope page's run badge no longer reads TRIG'D after a disconnect.** It
  changed only when a frame arrived, so it kept its last state for a scope the
  page had stopped following. It now shows a dash until the next frame (#747).
- **A `stop` typed in the scope page's console stops the measurement polling.**
  Only the Stop button did, so the panel kept re-arming a scope the console had
  just stopped. `start` and `start single` in the console now follow the same
  rule as their buttons (#747).
- **The scope daemon's log says the capture card stopped when it did.** Losing
  a Rigol's capture card was logged as "the oscilloscope stopped answering",
  and requests waiting at that moment were refused with the same words, though
  the scope was still answering (#784).

## [0.60.0] - 2026-10-26

### Added

- **The box debug service has a `POST /debug/halt` route.** It stops an OpenOCD
  net's core where it is, without pulsing nRESET, the same as `DebugNet.halt()` in
  the Python API, so HTTP clients such as the Rust crate can halt a part that executes
  in place. A J-Link net gets a 400 that points at a halt-first `.JLinkScript`.
  `GET /health` on the debug service lists `halt` in `features`.
- **`lager arm <net> get-acceleration` and `Dexarm.get_acceleration()`** print the arm's
  print, travel and retract acceleration, read from its settings report (`M503`).
  `Dexarm.read_settings()` returns that report, which includes the stored calibration.
- **The Rotrics Dexarm runs in the nightly bench.** Both arm suites run against a real arm
  every night. Each check compares a readback to its target, and the suites fail if the
  arm's stored calibration changes.
- **Custom drivers can use Python packages.** Name a hashed requirements file in
  `lager_driver.json` (`"requirements": "requirements.txt"`), and `lager drivers install`
  installs those wheels with the driver, in `/etc/lager/drivers/`, so they survive
  `lager update`. Each driver gets its own packages and cannot replace the box's. A
  `wheels/` folder serves boxes without internet. `lager drivers list` gains a Deps
  column, and `lager drivers reinstall-deps` rebuilds them after a Python upgrade.

### Changed

- **`lager update` installs the PicoTech SDK on a box that has none.** A box
  with no PicoScope headers in `/opt/picoscope/include` gets PicoTech's apt
  repo and the seven `libps*` packages, as `lager install` installs them, and
  its scope daemon is rebuilt with PicoScope support, so `lager install` is
  needed once per box. `lager update --skip-picoscope` leaves the SDK out. A
  box installed before v0.55.0 asks for its sudo password once to add the repo.
- **The nightly bench run now scans BLE, read-only.** A new suite,
  `test/integration/communication/radios.sh`, checks `lager ble scan`, its
  name filters and its timeout limits, and the Wi-Fi interface check the CLI
  makes before contacting the box. It prints device counts only, never device
  names or addresses. `wifi.sh` now skips its connect and delete-connection
  tests unless `WIFI_ALLOW_STATE_CHANGES=1`.
- **The nightly bench run now runs the UART and pin-conflict API scripts.**
  `test_uart_comprehensive.py` was rewritten to move real bytes through the
  CI UART peer, with hardware flow control left off because RTS and DTR drive
  the peer's reset. `test_pin_conflict.py` now uses `i2c1` and two GPIO nets
  in place of an SPI net on FIO0-FIO3, the bench's power-relay pins.
- **`test_supply_comprehensive.py` and `test_battery_comprehensive.py` are
  removed.** The nightly bench's `test_supply_Rigol_DP821.py` and
  `test_battery_Keithley_2281S.py` cover the same API with measured readbacks,
  and now also check the refusals the removed scripts had.
- **`lager arm <net> set-acceleration` reads the values back from the arm** and prints what
  the arm reports. If they are different from the values set, the command exits non-zero.
  `Dexarm.set_acceleration()` returns them, and raises `SettingNotAppliedError` instead.
  Without `--retract`, the arm keeps its current retract value. It used to be set to 60,
  and the default on firmware V2.4.x is 40.
- **`lager arm <net> disable-motor` asks for confirmation**, because the arm goes limp and
  drops. Pass `--yes` to skip the prompt.
- **The nightly bench run now tests the box-level commands.** A new suite,
  `test/integration/infrastructure/box_ops.sh`, checks `lager ssh` exit codes
  and output, a command in the box's `lager` container, the box lock (a second
  holder refused, read-only commands allowed, stale-lock release),
  `logs size`, `binaries add/list/remove` and `install-wheel`. Two new
  Python API scripts check what the box reports about itself and take a
  scratch net through add, rename, describe and delete.
- **The box lifecycle run now checks the version after every phase.** Each
  "Verify box healthy" step must see `lager hello` report the version that
  phase deployed, not just an answer (`tools/assert_hello_version.sh`).
  `lager update --check` must print a preview that agrees with its exit
  status, and report `in sync` straight after an update.

### Fixed

- **A box with the PicoTech SDK but no PicoScope attached no longer runs out of
  memory and drops off the network.** The scope daemon retried the PicoTech
  drivers every few seconds, and each failed open kept memory until the host ran
  out, typically overnight. It now asks the drivers only when a PicoScope (USB
  vendor `0ce9`) is plugged in.
- **The lager container's memory is capped below the host's.** The cap is three
  quarters of RAM, leaving the host at least 1 GiB, so a leak inside the
  container can no longer starve the box. Set `LAGER_CONTAINER_MEMORY_MB` to
  change it, or `0` to remove it.
- **The scope page header resets when the PicoScope is unplugged.** It went on
  showing the last capture's trigger status, sample rate and point count until
  the unit opened again; it now reads `STOP` with the rate and points blank.
- **The first `lager adc`, `dac` or `gpio` call after a USB-202 is power-cycled
  says to retry.** It failed with "hardware service did not respond (Connection
  aborted)" while the service restarted to find the unit again. It now says the
  service is restarting and to retry in a few seconds.
- **A Keithley 2281S saved as both a battery net and a power-supply net no
  longer blocks the battery net.** While the instrument simulates a battery,
  reading the supply net's state now returns at once, as `CH1/?/battery mode`
  in `lager nets state`, instead of holding the instrument for about 20
  seconds. During that time the battery net's commands failed with "device
  still busy".
- **A Rigol DP800 supply refuses a negative voltage or current set through the
  Python API, as `lager supply` already did.** `set_voltage()` and
  `set_current()` on a `Net.get(..., type=NetType.PowerSupply)` net sent the
  negative setpoint to the instrument. They now raise `ValueError` before
  anything is sent.
- **A net command with the net name omitted runs on the default net.** `lager arm position
  --box X` failed with "No such command '--box'", and `lager arm --box X position` listed
  nets instead of reading the position. This affects `arm`, `supply`, `battery`, `eload`,
  `solar`, `logic`, `energy`, `scope`, `usb` and `watt`.
- **`lager instruments` finds a Dexarm on firmware V2.4.x that has no saved net.** The arm
  prints `wait` every second when idle, and the scan read that line as the arm's reply.
- **`lager arm <net> move --timeout` and `Dexarm.move_to(timeout=)` time out on firmware
  V2.4.x.** That firmware acknowledges a move only when it is nearly done, and the timeout
  started at the acknowledgement, so a short timeout never expired. It now starts when the
  move is sent.
- **A Rigol MSO5000 with no HDMI picture is no longer left with its Measure menu open.**
  When pressing the HDMI output keys brought no picture, for example with the HDMI cable
  out, the box set the output back and pressed MOFF without seeing the screen, which
  opened the Measure menu. It now presses nothing more, and paces the keys 1 s apart. Each
  start that finds no picture tries the keys again, so after plugging the cable back,
  `lager scope NET start` or **Start** on the page brings the live view back with no visit
  to the scope (#742).
- **A Rigol MSO5000's trigger source no longer opens the Trigger menu over the live view.**
  `trigger edge --source`, `stream start` and the page's **Start** each set the trigger type
  to edge. Setting the type opens the scope's Trigger menu, even when the type is already
  edge, and the menu covered the right fifth of the live view until the daemon restarted.
  The type is now set only when it changes. The screen is then checked for the menu, which
  is hidden, as is one opened by a raw `:TRIGger:MODE` (#736).
- **A Rigol MSO5000 follows settings changed at its front panel.** The daemon read the
  scope's settings only when it opened it and after its own commands. A V/div knob turned
  at the scope left `status` on the old scale, and the live view converted with it: the
  trace was drawn twice as tall, with a wrong clip level. The daemon now reads the
  settings back one query at a time, every 150 ms, idle or acquiring: each shown channel's
  scale, offset and probe, every channel's display, the timebase and the trigger. A change
  shows within about two seconds. A scope that stops answering while stopped is noticed
  the same way, where it used to go unnoticed until the next command (#738).
- **An actuate net now refuses an unsafe Dexarm move, as `lager arm` does.**
  `Net.get(name, type=NetType.Actuate).actuate()` sent its saved position to the arm
  unchecked. It now raises `OutOfBoundsError` for a position outside the workspace, and
  `UnsupportedFirmwareError` on firmware older than V2.1.4, which swaps X and Y. In both
  cases nothing is sent to the arm. A long move no longer times out after 5 s (#715).
- **`lager adc`, `lager dac` and `lager gpi`/`gpo` on an MCC USB-202 recover after its USB port is cycled.**
  After `lager usb NET cycle`, these commands failed with "No MCC DAQ devices found" until
  the box's hardware service restarted, while `lager python` read the same net. The box now
  restarts that service itself when the unit is back on the bus. The first command after
  the cycle may still fail; the next one works (#729).
- **`lager install` with no terminal stops with the right message when the box's sudo needs a password.**
  The check asked the box `sudo -n true`, which a sudoers line granting NOPASSWD for
  `/usr/bin/true` alone satisfies. The install then went on and failed naming a file it
  could not install. It now asks `sudo -n -v`, which passes only when no command needs a
  password, and stops with the interactive-terminal message (#690).
- **The scope page clears the plot when a PicoScope is unplugged.**
  The page said the scope was unplugged and showed "Not streaming.", but the last trace
  stayed drawn until the unit opened again. The plot now drops it and shows an empty
  graticule (#681).
- **`lager usb NET cycle` on an Acroname or YKUSH hub holds the hub for the whole cycle.**
  The port was switched off and back on in two separate hub sessions, so another command
  could read or switch the port while it was dark. Both now run off, wait and on in one
  session, as Plugable docks already did (#502).
- **`lager usb NET cycle` no longer reports an empty port right after the port is powered on.**
  A cycle started within a second of `enable` or `toggle` said "no device on this port"
  because the device had not reached the USB bus yet. The cycle now gives a just-powered
  device up to 5 s to appear first. When nothing was seen, the message now says that
  nothing was on the bus when the cycle started (#730).
- **Moving a stopped Rigol MSO5000's time position no longer starts it.** The page's
  Position control and its `hpos` command re-armed the scope as a PicoScope needs, which
  restarted a stopped Rigol and lost the capture it held. The scope now moves its own
  window and stays stopped (#739).
- **`trigger uart`, `i2c` and `pulse` on a Rigol MSO5000 change nothing.** They set the
  sweep, the coupling and the trigger type before failing with "Function not found",
  which left the scope on that trigger with its Trigger menu open. They are now refused
  before anything is sent, and the Python `trigger_settings` refuse the same types and
  CAN (#740).
- **`stream start` on a Rigol MSO5000 with no capture card paired exits 1.** It printed
  "Streaming started" and exited 0, and `stream status` had no live-view line. Both now
  say to pair a card with `lager nets set-capture`. `stream start --json` reports the
  port of the scope's own daemon, not 8085 (#745).
- **Smaller Rigol MSO5000 fixes.** `trigger edge --level` reports the level the scope
  took, which it clamps to its screen. While a Rigol opens, `status` no longer says a
  PicoScope is opening. A missing scope's error no longer ends with an empty list of
  serials (#747).

## [0.59.0] - 2026-10-21

### Added

- **`hsm` nets for the Yubico YubiHSM 2.** `lager hsm` shows the device
  information, lists objects, generates asymmetric keys, prints public keys,
  signs data, deletes objects and resets the HSM. Python scripts get the same
  operations from `Net.get(name, type=NetType.Hsm)`. The password comes from
  stdin, `LAGER_HSM_PASSWORD` or a hidden prompt, never from an option. Lager
  does not store it. The box image adds the `yubihsm` package and a udev rule
  for `1050:0030`. See `docs/source/reference/cli/hsm.mdx`. `lager hsm
  generate` offers EC and Ed25519 only for now: the HSM can take more than a
  minute to generate an RSA key, longer than the box lets one device call
  run. Python scripts can generate RSA keys.
- **Custom drivers: control an instrument Lager does not include, with no change to
  lager-cli.** Install a driver bundle (`lager_driver.json` + `driver.py`) on a box with
  `lager drivers install`, add a net with `lager nets add-custom`, and every user drives it
  with `lager custom NET ACTION` or `lager TYPE NET ACTION`, built from the manifest the
  box serves. The driver is stored in `/etc/lager/drivers/` on the box only, survives
  `lager update`, and runs in its own process for each call.

### Security

- **A box no longer trusts the compromised eMudhra intermediate CAs after `lager update`.**
  `lager update` now upgrades the host's `ca-certificates` package on every run, before it
  fetches anything. In the container, Node.js moves from 20.18.1 (end of life) to 22.23.4,
  `certifi` is pinned to 2026.10.19 or later, and the base image is refreshed.
- **The CLI requires `certifi` 2026.10.19 or later**, which drops the root that signed the
  compromised eMudhra intermediates. Upgrade with `pip install --upgrade lager-cli`.

### Fixed

- **A Rigol MSO5000's rise and fall time are no longer the screen record's spacing.**
  Since the set came from the screen record, they read anywhere from 0.3 to 3 ms on an
  edge the scope times at 70 ns: the record is too coarse for an edge, and noise on the
  level started the timing early. The set now leaves rise and fall out, and the
  `/scope` page shows **Read** for them, which asks the scope for its reading once. Asking the scope at every refresh stalled the live view for about a second and
  drew the scope's readouts over the trace (#735). On every scope, rise and fall are
  timed from the last crossing of the 10% level before the edge, not the first.
- **A Rigol MSO5000 measurement keeps the readouts you put on the scope.**
  - The problem: a single `lager scope NET measure`, and each `measurement.<item>()` in
    Python, ended with `:MEASure:CLEar ALL`. That wiped every readout added at the front
    panel.
  - Lager now clears only the readout its own query added, which it counts in the live
    view. Without a live view it leaves its readout on the screen.
  - It puts the scope's measurement source back afterwards.
  - Readouts on the scope are no longer drawn as trace in the live view (#737).
- **Measurements a Rigol MSO5000 rejects now fail at once, and name the right command.**
  - `measurement.waveform_period_area()` and the eight delay and phase calls used to wait
    5 s and then blame `:MEASure:CLEar ALL`. Firmware 00.01.03.00.03 rejects their
    queries, so they now raise `UnsupportedScopeFeature` before anything is sent.
  - A raw query the scope rejects, through `net.query`, now names that query and the
    scope's error.
  - `measure_vavg` now asks for `:MEASure:VAVG?`, the header the scope answers (#741).
- **The `/scope` page's measurement panel no longer fails when a quantity is absent.**
  The box formatted every value in the set as a number. One the daemon left out, such as
  the period of a DC level, replaced the whole panel with "must be real number, not
  NoneType". Absent quantities are now left out of the reply, and the panel shows a dash.
- **`measurement.all()` on a Rigol's instrument net is refused.** It silently returned
  channel 1's values. It now says to use a channel net, as the CLI does.
- **The hardware service no longer writes secret arguments to its log.** The
  `/invoke` log line now masks keyword arguments such as `password`, `pin`
  and `private_key_pem`.

## [0.58.0] - 2026-10-20

### Added

- **A Screenshot button on the oscilloscope page.** It saves the waveform view as a PNG
  named `scope-<net>-<date>-<time>.png`, with a line under the trace giving the model,
  the net, the time per division, each shown channel's scale, the trigger, and the time.
  It works for every scope the page shows (`lager scope NET stream web`).
- **A new webcam viewer page, styled like the oscilloscope page.** Each webcam stream's
  page now has the oscilloscope page's header, colors and hideable controls sidebar. It
  adds a Net picker for the other streams on the box, the camera's model, frame size,
  frame rate, and a `LIVE` / `STALLED` / `WAITING` / `OFFLINE` status. It adds a
  **Snapshot** button that saves the current frame, and zoom **Out** / **Reset** / **In**
  buttons. New controls:
  - **Resolution and frame rate**, from the modes the camera offers. Streams were fixed at
    640×480. A mode the camera cannot stream falls back to the old one, and the page says
    why.
  - **Pan when zoomed.** Zoom used to crop only the centre. Drag the picture, use the arrow
    keys, or double-click a point to zoom in on it.
  - **Exposure** (auto or manual) **and gain**, shown only on cameras that have them. Gain is
    greyed out under auto exposure, since the camera sets it then.
  - **Rotate** in quarter turns, and **flip** either way, for cameras mounted sideways or
    upside down.
  - **Full screen.**

  Settings are kept with the stream, so every viewer sees the same picture and the settings
  return after a restart. The feed reconnects by itself after a dropped connection. On an
  access-gated box whose browser session has ended, the page says so and names
  `lager webcam url` instead of freezing on the last frame. The page is now plain files under
  `box/lager/static/webcam/`, served by each stream's server with a new `GET /api/info`. It is
  no longer HTML embedded in the streamer's generated script.

- **The ELP global-shutter camera (AR0234, USB ID `32e4:0234`) is detected as a webcam.**
  `lager nets add-all` and `lager nets add` offer it, on its capture node. Its serial is the
  same on every unit, so two on one box are listed as one camera; add the second net by hand.
- **Every image control a webcam has, on the viewer page and from the Python API.** White
  balance (auto or a color temperature), contrast, saturation, hue, gamma, sharpness,
  backlight compensation and power line frequency join exposure, gain, focus and brightness,
  each in the camera's own range. Controls you set are kept for the net, not the stream, and
  are put back each time it starts. The webcam net gains `controls()`, `set_control()` and
  `lock_controls()`, which turns every auto mode off and reads the camera back, for pictures
  that compare from run to run.
- **`snapshot()` and `frame()` on a webcam net read frames from the running stream.** A
  `lager python` script gets a JPEG or a numpy array without opening the camera, which the
  stream holds. `frame()` and the stream's new `/snapshot?raw=1` give the frame before the
  viewer's rotation and zoom.
- **`lager webcam NET start --open` also opens the stream in your browser.** On a
  stream that is already running, `start` changes nothing on the box, so
  `start --open` is also how to reopen the viewer with a fresh link.
- **`lager scope NET stream web` now says when no browser opened.** On a machine with no
  browser, such as over SSH, it used to print the link and nothing else. It now asks you
  to open the link yourself, as `lager webcam NET start --open` does.
- **`GET /nets/state?stream=1` streams each instrument's net states as they are
  read.** The box answers `application/x-ndjson`: one `states` line per instrument,
  and a final `done` line that lists the nets the 8-second deadline cut off. A box
  that supports it sets `netsStateStream` in `/status` capabilities. Without
  `stream=1` the answer is unchanged.

### Changed

- **The bench runs nightly and on each release tag, not on every merge to `main`.** A
  chain run holds the one bench for about an hour, so a run per merge kept it busy for
  most of the day and branch runs queued behind it. A merge now gets its first hardware
  result from the next nightly, whose failure alert links the commits since the last
  green run. A release-tag run tests the tagged commit, after waiting for that tag's box
  image, and files the alert if it fails.
- **The nightly bench run now tests the supply, LabJack, MCC USB-202, Acroname hub and
  USB port commands through the CLI.** Six bash suites run there for the first time:
  `supply.sh`, `multichannel_supply.sh`, `labjack.sh`, the new `usb202.sh`,
  `acroname.sh` and `usb.sh`. Each was rewritten to read every value back and compare it
  with what was set, or with what a fixture wire should measure, instead of passing on a
  zero exit code. The supply suites restore each channel's setpoints and protection
  limits when they finish. `supply.sh` now runs against a DP821 channel, not the
  Keithley 2281S, and moved from the weekly run to the nightly. `usb.sh` switches only
  the ports listed in `USB_TOGGLE_NETS`.

- **The nightly bench run now tests `lager debug` through the CLI.** `debug.sh` was
  rewritten for the current commands (`gdbserver`, `status`, `health`, `memrd`, `reset`,
  `erase`, `flash`) and runs as the last debug step. It reads flash back after each step,
  and erases the target once, only after confirming it holds the image it then reflashes.

- **The nightly bench run now runs 13 more Python API test scripts.** Six LabJack ADC/DAC
  scripts, four GPIO scripts and three USB-port scripts run in three new steps. Before they
  could run there:
  - The GPIO scripts drove `gpio16`/`gpio17` by default: on a bench, those pins switch the
    instruments' AC power. They now take the pin from `GPIO_NET` / `GPIO_NETS` (default
    `gpio18`) and refuse the relay nets.
  - The USB scripts switched every USB net, or `usb1`-`usb4`, which also cut power to the
    probes. They now switch only the ports in `USB_TOGGLE_NETS` (default `usb1`) and read
    each port's state back.
  - `test_dac_ramp.py` measures every step on `LOOPBACK_ADC_NET`, if one is set. Before, a
    step passed whenever the DAC accepted the value.
  - The ADC range checks match the LabJack T7's +/-10 V input range.

### Fixed

- **`lager debug NET flash` no longer erases the target when no image is given.** With no
  `--hex`, `--elf` or `--bin`, or with two of them, it erased the whole chip and only then
  refused, leaving the part blank. It now refuses before contacting the box.
- **`lager debug NET memrd --json` prints only JSON on stdout.** When the command had to
  connect to the debugger first, its "Auto-connecting" progress lines came before the JSON,
  so the output did not parse. Those lines now go to stderr, as the command's other
  progress messages already did.
- **Starting a webcam stream no longer changes the camera's settings.** Each start turned
  autofocus back on and wrote brightness 128, undoing a fixed focus or a locked picture set
  with another tool. On a camera whose brightness runs -64 to 64, that set it to the maximum.
  A start now applies only the controls set through lager. Focus and brightness also take the
  camera's range: the viewer and `/api/focus/manual` clamped both to 0-255, so a focus distance
  above 255 could not be reached.
- **A Rigol MSO5000 works while its capture card is missing.** If the card paired with
  `lager nets set-capture` is not on its port, or something else holds it, every command
  except the live view now works, instead of every command failing. The live view, `stream
  start` and `stream status` say why and list the USB ports that have a video device, and
  the next start tries the card again (#722).
- **The oscilloscope page connects by itself and says when its readings are old.** It
  used to wait for **Connect** even with the scope running. It now connects as soon as it
  knows the scope, and when another net is picked; **Start** still runs the scope. Once
  connected, the hint asks only for **Start**. When the stream closes, the measurements
  stay on screen, dimmed under "Not live: read before the stream closed."
- **`lager scope NET roll on` on a Rigol says "this scope has no roll mode".** It said the
  scope cannot stream, which has not been true since a Rigol got a live view. The
  `stream` docs no longer call streaming PicoScope-only.
- **A four-channel PicoScope offers all four channels as nets.** `lager nets add` and
  `lager nets tui` offered only channels 1 and 2 for a PicoScope whose USB product string
  names its series rather than its model, such as the 2000A. They rejected `--channel 3`
  and `--channel 4`. The box now takes the channel count from the model the scope daemon
  detected on the unit.
- **A Rigol scope's daemon is fully stopped before a new one starts.** After a new
  capture card is paired, the box restarts the scope's daemon. It used to start the new
  one while the old one was still closing, so the new daemon could find the scope's USB
  interface still in use and take a retry to open it.
- **`lager nets state` no longer waits 8 seconds on every run because one
  instrument is unplugged or does not answer.** The box now skips an instrument
  whose USB address is not on the bus (`instrument-absent`), cuts off one that
  takes longer than its own 3-second budget (`instrument-timeout`), and does not
  read it again for 30 seconds (`probe-cooldown`). A supply whose device lock is
  held now reports `device-busy`, not a null with no reason.
- **A Rigol MSO5000's live view keeps its frame rate while the `/scope` page shows
  measurements.** The daemon now computes a Rigol's measurement set from the channel's
  screen record, one read of about 0.2 s, instead of 14 `:MEASure` queries taking about
  5 s. Those queries stalled the live view to one or two frames a second, delayed every
  other page request, and left readouts on screen that were drawn as trace. The page
  refreshes a Rigol's readouts every 5 s instead of every 500 ms. It refreshes no scope
  from a hidden tab, and it stops when the box closes the stream. `measurement.all()`
  in Python gets the same faster set. A single `lager scope NET measure` still asks the
  scope, for its full-memory reading.
- **A Rigol MSO5000's live view reads the right volts after a volts/div change.** The
  scope keeps a channel's offset in divisions, so a new scale moves the offset in volts:
  2.56 V at 2 V/div becomes 1.28 V at 1 V/div. The daemon kept the old offset, so after
  `lager scope NET scale` the live view and `stream_frames()` were off by the
  difference. It now reads the offset back with the scale. A raw SCPI command sent
  through the daemon now refreshes its settings whichever command in a `;` list
  changes one, with or without the leading colon, and also when a query follows it.
- **A Rigol MSO5000's live view no longer shows a spike and a false "Channel A clipped"
  warning at the trigger position.** The scope draws its trigger-position marker inside
  the top of the waveform area, in an orange the live view took for CH1's yellow, so
  every frame had a spike to full scale there. The daemon now leaves the marker out,
  and calls a channel clipped only when it runs along the top or bottom edge for at
  least 3 columns. On the `/scope` page a Rigol's channels are drawn in the scope's own
  colours (yellow, cyan, magenta, blue), so the page matches the scope's screen.
- **A Rigol MSO5000's live view hides the scope's side menu when it comes back.** Pairing
  hid the menu once, but it could open again later and cut off the right fifth of the
  live view for good. The daemon now watches the frames, and when the right of the trace
  has been empty for a second, it checks the screen as pairing does and hides the menu it
  finds.
- **A Rigol MSO5000's live view comes back after a power cycle without a visit to the
  scope.** A power cycle turns the scope's HDMI output off, and no SCPI command turns it on.
  When the capture card shows no picture, the box now presses the scope's keys through
  Utility > IO > HDMI > Output, once each time it opens the scope. If that brings no
  picture, it sets the output back.
- **The pull-request gate now runs every CLI command group.** The `lager usb`, `ble`,
  `blufi`, `wifi`, `router`, `i2c`, `spi`, `scope`, `logic`, `supply`, `battery`, `defaults`,
  `instruments` and `box-config pip|udev|volume|restart` commands are checked for the exact
  request they send to the box, and the MCP integration tests now run instead of only
  being collected. A failed import in the `lager python` tests now fails the gate instead of
  skipping them.
- **Bench checks that could not fail now can.** `nets.sh` called `nets create`, `create-all`
  and `create-batch`, which no longer exist, and passed on any output; it now drives
  `nets add`, `add-batch`, `show`, `describe`, `rename` and `delete` and reads every result
  back. Checks in `uart.sh`, `jlink_script.sh`, `deployment.sh`, `supply.sh`, `battery.sh`
  and `generic.sh` that passed on both branches, or never checked that bad input was
  refused, now have real failure branches.
- **A skipped bench check now fails the step.** The J-Link CLI suite and `deployment.sh`
  are gated with a skip limit, and the debug, USB-202, LabJack and custom-binaries API
  tests take one through `LAGER_BENCH_MAX_SKIPS`. A test step turned off by a repository
  variable is named in the run annotation.
- **A bench job that leaves the box locked now fails.** The lock release is the last box
  command of every bench job, and a lock the run still holds there fails the job instead
  of a warning on a green run. Bench: Extended releases its lock too.
- **`deployment.sh` and `devenv.sh` run nightly instead of weekly.** Both are read-only.
  The nightly also uploads, runs and removes a custom binary with `lager binaries`.

## [0.57.0] - 2026-10-16

### Added

- **`lager uart -i --no-echo` for devices that do not echo commands.** Interactive mode
  then shows every received line, with no echo filtering. The default, `--echo`, keeps
  hiding the device's echo of each command.
- **A Rigol MSO5000 now has the same live view and controls as a PicoScope.**
  Its trace is taken from the scope's HDMI output through a USB HDMI capture
  card, so the web scope page, `lager scope ... stream`, status, acquisition,
  holdoff, display, FFT and cursors all work on a Rigol net. Pair the scope
  with its card once with `lager nets set-capture <net>`, and turn on the
  scope's HDMI output under Utility > IO > HDMI. A power cycle can turn it
  off again; every command still works, and the live view returns when the
  output is back on and acquisition is started again. Without a card,
  everything but the live view works.
  `stream start` and `stream config` take channels C and D as well. A scope with no card, or whose
  HDMI output gives no picture, can take its live view from its own
  screenshot over USB instead with `lager nets set-capture <net> --screen`,
  at a few frames a second.
- **A Rigol scope net in a Python script answers `measurement.all()`, `capture()`
  and the streaming calls, as a PicoScope net does.** `measurement.all()` returns
  the scope's own measurements in one call. `capture()` returns the scope's exact
  record. `stream_start()`, `stream_frames()` and `stream_capture()` need a live view
  paired with `lager nets set-capture`, and say so when there is none.

### Changed

- **A Rigol MSO5000 is driven through the oscilloscope daemon.** The daemon
  holds the scope's only connection, so `lager scope`, `lager logic`, Python
  scripts and the web page no longer contend for its USB interface.
  Measurements are still taken by the scope itself. Channels are named A to D
  everywhere, so the trigger source reads back as `A`, not `CHAN1`.
- **The oscilloscope daemon is built on every box**, with or without the
  PicoTech SDK headers; without them it drives Rigol scopes only.

### Fixed

- **Viewer links on an access-gated box no longer claim a lifetime they do not
  have.** `lager webcam start`, `start-all` and `url`, and `lager scope NET stream
  start` and `stream web`, said the link "stays valid for about N minutes", where N was
  whatever was left on the cached sign-in token. The token only has to be valid when the
  link is opened. After that, the gateway decides how long the viewer lasts: up to 24
  hours on a current gateway. The note now says how long the link can still be opened,
  and what to run if it has expired or the viewer asks for sign-in again. The CLI also
  renews the sign-in before it prints a link if less than half of the token's lifetime
  is left, so the link can be opened for about 15 minutes. The link is on a line of its
  own, the note is under it, and the stop command comes last. `stream start` now prints
  the stop command too.
- **A failed DFU run now reports why it failed.** The error from `POST /usb/dfu`
  quoted only the last 3 lines of stderr, and stdout only when stderr was empty, so
  `dfu-util`'s DFU suffix warnings hid the device status lines a raw download writes
  to stdout. It now quotes the end of both streams, each labelled and capped
  separately.
- **`lager uart -i` no longer hides the reply of a device that does not echo commands.**
  After each command it dropped the first received line as the device's echo, so a device
  that answers without echoing showed a blank line instead of its reply, and a reply with
  no line ending stayed hidden. That line is now dropped only when it is the command
  itself; anything else is shown at once.
- **`lager install` of a branch or commit keeps the box serving while it
  builds.** The new image is now built before the running container is
  stopped, so the box is down for seconds instead of the whole on-box build
  (about 15 minutes cold). A failed build now leaves the previous container
  running instead of none.
- **The bench workflows release their own box lock again.** `tools/bench_release_lock.sh`
  asked `lager hello` who held the lock, and `hello` says nothing about a lock held under the
  caller's own CI identity, so the cleanup step of the run that took the lock reported "No box
  lock held" and left it. Every green Nightly left the bench box locked until the next run. The
  probe now asks under a separate holder, so it sees the run's own lock and releases it.
- **A command a Rigol MSO5000 refuses is now an error.** Before, the scope
  put the refusal in its error queue and the command reported success. That
  hid several faults, now fixed:
  - `lager logic <net> enable` and `disable` sent a form of the command this
    firmware refuses.
  - Measurements on a logic net never switched the scope to the digital
    channel, which the scope also measures only while the channel is shown.
  - The trigger mode, coupling and edge slope set from Python were sent in a
    form the scope refuses.
  - Cursors used commands from older Rigol scopes. They now use the
    MSO5000's, and an x position counts from the centre of its 1000-pixel
    grid rather than from pixel 240.
- **Scope commands refused while a PicoScope is opening show the reason on its own.** A refusal
  such as "opening the oscilloscope (25 s so far); a PicoScope that was just plugged in can take
  about a minute" was shown as `Error: Hardware error: Function call failed: ...`, although the
  open was still in progress. The same applies to "no oscilloscope available" and to a request
  dropped when the unit was unplugged. Other hardware errors keep their prefix.


## [0.56.0] - 2026-10-13

### Added

- **Every `lager python` run now has a run record.** The box writes a JSON
  record of what ran, on which box, in which state, and what came out: file
  hashes, the box and net state with instrument serial numbers, exit reason,
  and output hashes. The box keeps the records of its most recent 500 runs.
  Tag a run with `--label KEY=VALUE`, and record facts from a script with
  `lager.record_value()`. See `docs/reference/run-record.md`.
- **Each run has its own output folder, and `--download` brings all of it
  back.** Write files to `lager.output_dir()`. Every file in it is listed, with
  its hash, in the run record. `lager python --download` copies all of them,
  with the run record, into a new folder named after the run, and warns when
  the output or a file does not match the record.

### Changed

- **`lager python --download` no longer takes a path.** It is a flag that
  brings back every file the script wrote to `lager.output_dir()`. A command
  line that still passes a path stops with a message that says what to change.
  `--allow-overwrite` is no longer needed: each run's files go into a new
  folder.

### Fixed

- **`lager python` no longer exits 0 when the output stream ends without an
  exit code.** A dropped connection or a box restart mid-run now exits 255 and
  prints `Failed to retrieve script exit code.`
- **`lager python --passenv NAME` with `NAME` unset is a usage error, not a
  traceback.**
- **`lager debug <net> erase` on an nRF5340 application core erases the flash.** With J-Link
  V9.50, a full chip erase there could print `Erasing done.` and erase nothing, and so could the
  erase before `lager debug <net> flash`. J-Link now erases the 1 MiB of internal flash from `0x0`
  as a range, and the box checks that it reads back as `0xFF`. If it does not, the erase fails. The
  UICR is not erased.

## [0.55.1] - 2026-10-12

### Removed

- **nrfutil is no longer installed in the box image**, nor its `nrf5sdk-tools` and `device`
  commands, and `NRFUTIL_HOME` is no longer set. Nothing in lager called it. A script that
  ran nrfutil on the box must now install it itself.

### Fixed

- **`lager install` asks for the box's sudo password once on a fresh box, with or without
  Docker.** Docker, the buildx plugin and the PicoTech SDK are now installed in the one sudo
  session. Before, each was installed in a separate session that asked for the password again.
  The official buildx binary, used when the distribution's package does not run, is checked
  against a pinned SHA-256 before it is installed. A box that is already installed asks for the
  password once more on its next `lager install`, because the session changed.
- **Unplugging a streaming PicoScope resets the live session.** The daemon
  closed the unit and opened it again, but the Pico driver in that process
  still had the previous run, so Start failed until `lager scope <net> stop`.
  The page also kept the last trace up, as if nothing had happened. Start
  after a replug now runs on a new session, and the page says the scope was
  unplugged.
- **A PicoScope that was just plugged in no longer reports as wedged.** Its
  driver can take about a minute to open a cold-plugged unit, and for most of
  that minute every command said to reconnect it, which started the wait
  over. Commands now say the open is in progress and how long it has run;
  only an open still running after two minutes says to unplug the scope.
- **battery/supply TUI no longer prints a traceback on exit.** Quitting `lager battery <NET> tui`
  or `lager supply <NET> tui` while state updates were arriving could print a `NoMatches`
  traceback after the TUI closed. Typing `q`, `quit` or `exit` at the prompt now also tells the
  box to stop monitoring, as Ctrl+C already did.
- **Ctrl+C quits the battery/supply TUI on every supported Textual.** On older Textual releases, such as
  3.2.0, the command input took Ctrl+C as copy even with nothing selected, so `lager battery <NET> tui`
  and `lager supply <NET> tui` never quit. Ctrl+C now copies when text is selected and quits
  otherwise. (#685)

## [0.55.0] - 2026-10-09

### Added

- **PicoScope support covers the 2000, 2000A, 3000A, 4000A and 5000A series.** The box reads
  the attached model's channels, voltage ranges, timebases and resolution from it, and
  `lager scope` sets volts/div, timebase, coupling and probe and takes measurements on a
  PicoScope, where most of these answered "not supported". An 8-channel 4824 works as a
  four-channel scope, on channels A to D.
- **`lager install` installs the PicoTech SDK, drivers and headers, for every supported
  PicoScope series**, unless given `--skip-picoscope`. It checks for the headers, so a box
  that has the drivers without them is topped up. A box builds its oscilloscope daemon when
  it starts on new daemon sources or new PicoTech SDK headers, so `lager install` and
  `lager update` deploy it. The daemon drives each series whose headers are installed, so a
  box with only the 2000-series SDK gets one too. A box with no series' headers skips the
  build; if a PicoScope is attached, `lager update` and the box's startup log say the scope
  daemon is unavailable and name the packages to install. A box without a PicoScope prints
  nothing new.
- **A live oscilloscope page at `http://<box>:9000/scope`**, which `lager scope <net> stream
  web` and `stream start` link to, with a sign-in token on a box behind an access gateway. It
  streams a PicoScope's trace at the display's frame rate, follows settings changed from the
  terminal, and has a console that takes the `lager scope` commands, with `help`,
  `help <command>` and `<command> --help`.
- **Display modes on the live page:** persistence, XY, zoom with an overview bar, a math trace,
  an FFT pane, vertical and horizontal position, and a trigger-level marker. A badge shows
  whether the scope triggered, auto-triggered, rolled or stopped, and the console resizes by
  drag or with the arrow keys.
- **The scope page hides its controls sidebar.** **Hide sidebar** in the header does it, and
  so does `sidebar off` in the page console. `sidebar on` brings the sidebar back. `sidebar`
  with no argument says which it is. The page keeps the choice for the next visit.
- **Roll mode on a PicoScope 2202, 2203, 2204(A) or 2205(A).** At 50 ms/div and slower in
  auto, the screen scrolls as the signal arrives. `lager scope <net> roll auto|on|off` sets it.
- **More PicoScope settings in `lager scope`:** `trigger holdoff`, `acquire` for averaging,
  `display` for the live page's modes, and `fft` for the strongest components of a channel's
  spectrum. `status` prints every setting, and `trigger` with no subcommand prints the trigger.
- **Capture cursors on a PicoScope.** `lager scope <net> cursor time T1 T2` and `cursor volts
  V1 V2` mark the capture and report the differences, `cursor` alone reads them back, and the
  live page draws them.
- **The oscilloscope daemon recovers when a scope is unplugged or its driver fails.** It closes
  the scope and opens it again, answers commands meanwhile with the reason, and fails a command
  that the scope leaves unanswered after 30 seconds.
- **An oscilloscope is now a `scope` net, and each of its inputs a `scope-channel` net.**
  Channel settings (enable, volts/div, offset, coupling, probe, measurements) go to a
  channel net, and everything else (timebase, trigger, run and stop, cursors) to the scope
  net. A scope setting sent to a channel net still works, and a channel setting sent to the
  scope net is refused with the channel nets to use instead; saved scope nets convert
  themselves to `scope-channel` nets, next to a new `scope` net, the first time a box reads them.
- **The box caps its service logs.** Each log rotates to `<log>.1` past 32 MiB, checked when the
  service starts and every five minutes. `LAGER_LOG_MAX_BYTES` sets the cap.

### Changed

- **A PicoScope refuses GND coupling.** It has no ground relay, and the 2000 series applied GND
  as AC, so the input stayed live while every reading said GND. Use DC or AC, or turn the
  channel off.
- **Time/div on a PicoScope is a tenth of the capture window, as drawn.** The capture spanned
  eight divisions. The box reports the timebase that the scope runs at: a 2204A asked for
  1 ms/div reports 1.024 ms/div.
- **`lager scope` exits 1 when a PicoScope refuses a command.** A refused trigger and the
  front-panel cursor commands (`cursor set-a` and the rest), which a PicoScope has no screen
  for, exited 0.
- **`lager scope <net> stream start` enables the net's own channel by default**, where it
  always enabled A. `stream config` with no setting to change is refused.
- **The live page's position controls are in volts and seconds, not divisions, and the
  console's `position` is now `hpos`.** `hpos 100ms`, `hpos 0.1` and `hpos 1e-3` all work, and
  `position` still parses for one release; the new `vpos B -0.5` moves a trace on screen only,
  leaving the capture and measurements alone. Each sidebar field has a unit selector, and the
  horizontal one applies a typed value on Enter. Up and down buttons inside each field step the
  last digit shown, as the arrow keys do: `1.19` steps to `1.20`.
- **The live page's `offset` refuses up front on a scope with no analog offset** (a legacy
  2000-series PicoScope such as the 2204A) and points at `vpos`; on a 2000A, 3000A, 4000A,
  5000A or a Rigol it works as before.
- **The box image's `pytest` moves from 6.2.5 to 8.4.2.** A test suite run on
  the box (`lager exec`, `lager python`) now runs under pytest 8; check a suite
  against the removals listed in pytest's 7.0 and 8.0 changelogs. `PyYAML`
  (6.0.3), `hidapi` (0.15.0) and `psycopg2-binary` (2.9.13) move to releases
  with Python 3.13 and 3.14 wheels.

### Removed

- **The PicoScope daemon's network ports, its WebTransport stream, and the old page at
  `http://<box>:8080/web_oscilloscope.html`.** The daemon listens inside the box only, on
  loopback port 8085 and a Unix socket, and the browser, the CLI and scripts reach it through
  port 9000. Captures travel as binary frames of raw samples, not JSON.

### Fixed

- **A container that mounts `~/.lager_gateway_auth` now shares one live session
  with the host.** Every command against a gated box used to fail in such a
  container, and a sign-in on the host never reached it. The CLI now saves the file
  in place, so a sign-in or token refresh on either side reaches the other. Update
  the CLI on the host and in the container at the same time. `lager devenv
  terminal` and `lager exec` now mount the session for you.
- **A busy file is no longer reported as a busy USB device.** `[Errno 16]` naming a
  file path now says which file could not be written and how to mount it, rather
  than "USB device busy" with advice to run `lager diagnose`. The `--debug` hint
  now shows the form that works: `lager --debug <command>`.
- **Disabling a channel on the scope page removes its trace.** `disable B`, or the
  channel's switch, stopped that channel's samples, and the capture already on screen
  kept drawing them, so the trace froze in place. It now goes when the channel goes off.
- **`hpos` in the scope web UI console is now held to the screen.** A value outside 5 divisions
  went to the box as typed, with no note: at 1.02 ms/div, `hpos 100ms` put the trigger about 98
  divisions off screen. The console now moves it to the limit and writes the same note as the
  sidebar **Position** field. `hpos` with no value is a read and does not change.
- **Leaving a scope Position field without typing in it no longer applies it again.** The field
  shows six significant figures. For a horizontal position with more digits than that, such as
  `hpos 1.2345678e-3`, clicking into the field and out again, or pushing Escape and then leaving,
  sent the rounded value to the box. That re-armed the scope and changed the position slightly.
  The vertical fields had the same fault on the page alone. A field now applies on leaving only
  if you typed in it. Two related fixes: holding an arrow key sends one value at a time, so the
  box can no longer finish on an older value than the field shows. And the arrow keys work on a
  value with more than 100 decimal places, such as `1e-101`, where before they did nothing.
- **The console of the scope web UI no longer changes a channel you did not name.** `scale`,
  `coupling`, `probe`, `offset`, `measure` and `spectrum`, typed with no channel, went to the
  lowest-numbered channel even when it was off. With channel A off and B on, `scale 0.5` changed
  A, with a reply that named no channel, because the box applies a setting to a channel that is
  off. If
  you set the scale, coupling, probe or offset from the console with channel A off, check the
  settings of each channel. A measurement was refused instead ("channel A is not enabled, so
  there is nothing to measure"), so no console reading came from the wrong channel. These
  commands now use the first channel that is on, as the measurements panel does, and each
  reply names the channel, as in `channel B: Vertical scale 0.5 V/div`. A command can name a
  channel: `scale B 0.5`, `coupling B ac`, `probe B 10`, `offset B 0.1`, `measure B vpp`. With
  every channel off, `measure` says so without sending a request.
- **A PicoScope triggers at the level asked for.** The trigger thresholds sat ten percent
  below the requested level, with a hysteresis scaled to the level, so at the default 0 V any
  noise triggered and a signal with ringing made the trace jump sideways between captures.
- **A PicoScope no longer returns a block it is still filling.** The acquisition loop polled
  for readiness straight after re-arming and could act on the previous block's ready flag,
  which made the trace jump sideways every few frames.
- **A scope measurement no longer describes the capture from before a settings change.** The
  daemon now discards its last capture whenever a request re-arms the scope, not only when a
  client arms it explicitly.
- **Setting a PicoScope's time/div takes effect at once.** It was the one setter that did not
  re-arm, so a new timebase waited for some other change, and the capture's time axis
  disagreed with its samples.
- **Run keeps the trigger mode.** Pressing Run in the web UI, or calling `run()`, put a
  PicoScope into auto, so Normal behaved like Auto. Single-shot is the one mode Run still
  moves, to auto, because single-shot stops after one capture.
- **Choosing single-shot as the trigger mode arms the scope**, as the Single button does.
  `lager scope <net> trigger edge --mode single` and the web UI's trigger menu now capture
  once and stop.
- **A scope's trigger settings can be read back.** The box answers `get_capture_mode`,
  `get_trigger_source`, `get_trigger_slope` and `get_trigger_level`, the web UI's trigger
  panel shows the instrument's settings instead of its own defaults, and each trigger control
  sends only its own setting.
- **The web UI offers only the time/div steps a PicoScope has.** A 2204A's steps double from
  8 µs, so the old 1-2-5 list was rounded on every pick, and the dropdown rebuilt itself in the
  middle of a change and appeared to ignore or undo it.
- **A Rigol MSO5000 keeps the trigger level it is sent.** The level was written as
  `:TRIGger:EDGE:LEVel <level>,<source>`, a form the instrument rejects without an error, so
  every level set on a Rigol was discarded. It now sends the one-argument form, in the units of
  the trigger source.
- **A Rigol saved without a VISA address no longer takes a LabJack's device lock.** Its lock
  key fell through to `labjack:ANY`, so its scope commands queued behind unrelated GPIO traffic.
- **`Net.get` returns a working driver for a PicoScope net.** Every call raised `Hardware
  module not found`. A PicoScope net now has the methods a Rigol net has, plus `capture()`,
  `stream_frames()` and `stream_capture()`, which take each capture once, and a method that a
  PicoScope lacks raises `UnsupportedScopeFeature`.
- **A PicoScope's trigger level holds through a probe.** With a 10x probe, a 1.0 V level read
  back as 0.1 V, and changing the probe turned a 1 V trigger into a 10 V one.
- **`lager scope <net> trigger edge` changes only the settings it is given.** `--mode`
  defaulted to normal and `--coupling` to dc, so setting a level put a single-shot trigger
  back in normal and an AC-coupled one back to DC.
- **On a PicoScope, `trigger edge --source` takes a channel net, as on a Rigol**, or a channel
  letter or number.
- **`lager scope <net> stream capture` prints the `scp` command for where the file is.** It
  always named `/tmp/<output>`, which was wrong for any other path.
- **`docker stop`, and with it `lager update`, stops the box's services cleanly.** The stop
  signal reached none of them, so each was killed outright, and a PicoScope killed mid-capture
  took minutes to open again.
- **Two processes saving nets at once no longer leave the nets file half-written**, which read
  as no saved nets. They shared one temporary file.
- **The MCP API reference lists the scope methods that exist.** The `Analog` entry offered
  `enable()`, `disable()`, `measure()` and `trigger()`, which a scope net lacks, and the
  oscilloscope test pattern named a `Scope` net type that `NetType` does not have.
- **Code derived from two MIT-licensed projects now carries their notices.**
  `cli/simple_hdlc.py` is derived from simple-hdlc, and `box/lager/blufi/` is
  ported from Espressif's EspBlufiForAndroid, whose license covers use with
  ESP8266/ESP32 chips only. `NOTICE` has both license texts, the `lager-cli`
  wheel and sdist ship a `NOTICE`, and each derived file names its upstream; the
  0.48.0 note that the wheel "contains no third-party code" was wrong.
- **Two LabJack U3s on one box can now each have nets.** A U3 reports no USB
  serial number, so every U3 had the address `USB0::0x0CD5::0x0003::::INSTR`
  and `lager nets add` refused a net on either; the address now names the USB
  port (`...::port-1-1.3::INSTR`), and the box opens the U3 on that port. A net
  stays with its port, a net saved by an earlier release still opens the first
  U3 found, and the 0.46.0 note that a box with two U3s "still opens the free
  one" was wrong.
- **The box image now carries the license texts of LabJack LJM and libphidget22.**
  Both licenses (MIT with bundled Boost and Apache-2.0 parts, and BSD-3-Clause)
  require the notice to travel with each copy; they are now in
  `/usr/share/licenses/lager/vendor/`, and `THIRD_PARTY.md` records both licenses.

## [0.54.0] - 2026-10-07

### Added

- **The box's serial-port listing now says what each port is, not just where it
  is.** Each `cables` record from `GET /custom-devices/list` gains `manufacturer`,
  `product`, `interface`, `by_id` and `by_path`, and each is `null` when unknown.
  The change is additive: every existing key is unchanged. `by_id` and `by_path`
  are the `/dev/serial/...` names, which survive a replug that renumbers the tty.
  `interface` tells apart the ports of one multi-port chip. When `serial` is
  `null`, prefer `by_path`, because identical serial-less adapters share one
  by-id name. `lager nets assign --list` shows the product and durable path.

### Fixed

- **`lager uninstall` and `lager install` now stop every SSH key-sync poller a
  previous run left on the box.** A poller the PID file no longer named kept
  rebuilding `~/.ssh/authorized_keys` until reboot, and could revoke registered keys
  after a reinstall. `start_box.sh` now names the poller `lager-ssh-sync` and stops
  every earlier one, and `lager uninstall` stops it in Step 1.
- **`lager install` and `lager update` no longer leave the box locked after they
  restart its services.** They released their box lock with a single request, which
  could arrive before the restarted service was answering. The lock then stayed
  held for its full TTL, an hour for an install. The release now retries for up to
  90 seconds. If it still fails, the command prints the `lager boxes unlock`
  command that clears the lock.
- **A bench job that cannot release its box lock now says so.** The end-of-job and
  recovery releases discarded every error, so a lock left on a box whose service was
  down blocked the run's own re-run with no warning. They now retry, release only a
  lock held by a run of this repository, and report a lock they could not clear with
  the `lager boxes unlock` command.

## [0.53.1] - 2026-10-06

### Fixed

- **A J-Link under an unlisted USB product ID now appears in `lager instruments`,
  `lager nets tui` and `lager nets add`.** The box scanner knew five SEGGER product
  IDs, so a probe such as an on-board J-Link OB was skipped. It now lists any vendor
  ID `0x1366` device as a debug instrument, named `J-Link` when its model is not
  listed; `J-Link_OB` (`1015`) and `J-Link_OB_2VCOM` (`1051`) are new named models.
- **A bench run no longer reports green for checks that did not run.** A skipped
  UART round-trip now fails the nightly, and an unreachable Acroname hub, USB-202 or
  LabJack T7 fails its suite. The USB-hub, Keithley battery, Rigol mode and RTT
  checks now read back what they set.
- **`box_config.sh` fails when it cannot write the box config.** It used to go on
  and re-apply the old config, so the checks after it tested the wrong thing.
- **A bench re-run is no longer blocked by the failed run's box lock.** Every bench
  job now releases a lock left by a dead run of this repository before it starts. A
  lock held by anyone else is left alone, where Bench: Extended used to force any lock.
- **One stale API answer no longer makes the bench watchdog report a dead schedule.**
  It cross-checks the scheduled-runs query against the all-events query it already
  reads, and reports a stale answer as a warning.
- **Every bench suite gated on a failure count also has a skip limit.** A suite that
  starts skipping checks now fails Bench: Extended instead of reporting green.

## [0.53.0] - 2026-10-02

### Added

- **`GET /nets/state` entries carry an `enabled` field** (`true`/`false`) for USB,
  power-supply, battery and electronic-load nets, present only when the on/off state
  was actually read, so a consumer no longer has to parse the `state` text. The box's
  `/status` advertises this as `capabilities.netsStateEnabled`.

### Changed

- **`lager install` and `lager update` deploy this CLI's release tag by default, not `main`.** With no `--version`, lager 0.52.0 deploys `v0.52.0`, so a new box runs a release, uses the pre-built image, and `lager hello` no longer reports `not a release build`. Pass `--version main` for the latest development code. A default `lager update` never rolls a box back: a box ahead of the CLI's release is left where it is, even with `--yes`.
- **`lager uninstall` keeps `/etc/lager` by default.** Saved nets, box config and SSH key registrations survive an uninstall, and a reinstall picks them up again. `--purge-config` deletes them after a backup to `~/lager-backup-<timestamp>/` on the box, and prints how many saved nets it is removing. A purge keeps the key registrations and the `--no-publish` marker, and on a box managed by a control plane also keeps that control plane's files unless `--include-control-plane` is passed. `--all` no longer implies a purge, and `--keep-config` is accepted as a no-op.
- **`lager uninstall --all` revokes this machine's key only inside lager's managed block of `authorized_keys`.** A copy placed by anything else, or a key that another registration still holds, is left in place, so a key shared across several machines keeps working for the others.
- **`lager hello` shows `(release)` for a box on its release tag.** The line was `Version: 0.52.0 (v0.52.0@b73aa66)`; it is now `Version: 0.52.0 (release)`. A branch, a commit, or a tag that does not match the version still shows the full `<ref>@<commit>`.

### Fixed

- **`lager install` and `lager update` no longer leave a box with no lager container over a port conflict.** Before they stop anything, they now check that no other container holds a host port that lager publishes, and stop with the port and the container named if one does. A `docker run` that fails over a port says which one, and the half-created container is removed.
- **On a box with a gateway in front of lager, a start with no `--no-publish` marker no longer publishes over the gateway.** If a container on `lagernet` already publishes lager's API ports, `start_box.sh` starts lager in `--no-publish` mode and writes the marker again. `lager install` and `lager update` also warn when such a container runs but `/etc/lager/control_plane.json` is gone, because that box must be re-linked from its control plane.
- **A gateway's report that lager is down behind it is shown as that.** When a gateway answers `502` with `X-Gateway-Error: upstream_unavailable`, the CLI says that the lager service behind the box's gateway does not answer, and suggests `lager update`. Before, the gateway closed the connection and the CLI reported a failed connection.
- **`lager energy --box <box>` lists the box's energy-analyzer nets.** The group had no `--box` option, so the form its own help shows failed with `No such option '--box'`, and the listing could reach only the default box. A group-level `--box` also serves `read` and `stats` when they are given none, as in `lager watt`.
- **Ctrl+C ends `lager uart` in under a second, and the box is told the session ended.** The socket.io clients let engine.io install a process-wide SIGINT handler. It disconnected before the CLI's own teardown ran, so `stop_uart` was never sent, and the disconnect waited 3 s for a WebSocket close frame that the box's server never sends. The four socket.io clients now leave SIGINT to the CLI, and the UART and RTT teardowns wait at most 0.5 s for the close.
- **`lager ssh-setup` installs its key on a key-only box that one of your keys already reaches.** It refused with "none of your keys reaches it yet", although a key had just answered its probe. It now runs `ssh-copy-id` over that key, with no password prompt. A key-only box that no key reaches is still refused.
- **`lager install` without a terminal says that it needs one.** When the box's sudo needed a password, the first error named a file it could not install (`etc_lager_perms.sh`), and the missing terminal showed only in ssh's and sudo's output below it. Install now stops before the sudo session and says to run it in a terminal. A box that needs no password still installs without one.
- **The box's BLE `Central()` makes its own event loop when none is passed.** It called `asyncio.get_event_loop()`, which raises with no current loop: off the main thread today, and in any synchronous script on Python 3.14. Pass `loop=` to share a loop.
- **An Acroname USB net that is powered now reports `enabled`.** `lager usb <net> state`, `lager nets state` and `lager usb <net> toggle` decided from the port's power and data bits together, so a port powered with its data lines off read `disabled` and `toggle` left it on. They now follow port power on every Acroname model; boxes pick this up with `lager update`.
- **A USB net saved with an integer `pin` of `0` now controls port 0.** It was treated as having no pin, so the net read the port named by `channel` or was not found at all.
- **The box log now warns when an Acroname net's address has no hub serial and more than one Acroname hub is attached.** Such a net binds whichever hub answers first, so its state and switching can belong to another hub; add the hub serial to the net's address.
- **A power supply, battery or electronic load whose output state cannot be read is
  reported as unknown, not off.** `lager nets state` shows `?` in the on/off slot
  (`CH1/?/3.30V/0.120A`), the `state` actions of `lager supply`, `lager battery` and
  `lager eload` print `UNKNOWN`, and the supply and battery TUIs show `--`. Covers the
  Rigol DP800 and DP700, EA, Keithley 2281S and Rigol DL3021; the DP800 also now
  accepts `1`/`0` replies, which it read as off.
- **Battery readings that fail are reported as missing, not as 0.** A failed terminal
  voltage, current, state-of-charge or open-circuit voltage query read as `0.00V` /
  `0%`, which looks like a flat battery.
- **A YKUSH port whose state read fails is reported as unknown, not enabled.**
- **A LabJack T7 GPIO, ADC or DAC net saved with an integer `pin` of `0` now reads in
  `lager nets state`.** An ADC or DAC net on pin 0 also blanked every other ADC or DAC
  net on that T7.
- **Two USB nets on the same hub port both report its state.** One of them was shown
  as unreadable.
- **A watt meter or energy analyzer reading that is missing shows as `?`, not 0.**

## [0.52.0] - 2026-09-30

### Added

- `lager login <url> --web` signs you in on the auth server's web page instead of asking for a password in the terminal, which also lets accounts that use single sign-on and have no password sign in. On a machine with no browser, `--no-browser` prints a link to open anywhere and asks for the code that the page shows. The auth server must support browser sign-in (gateway auth contract §3.4).

### Changed

- **Every merge to `main` now runs the bench chain.** `nightly-bench.yml` also
  triggers on push to `main`, skipping pushes that change only documentation. A
  burst of merges runs once, on the newest commit. The alert for a failed run
  links the commits added since the last green run.

### Fixed

- **A second bench chain can no longer run between another chain's two jobs.** One
  chain's lifecycle job could deploy its commit in the gap before another chain's
  integration job. The ref check then failed, and that run produced no hardware
  result. `nightly-bench.yml` now holds its own concurrency group for the whole run.
- **The bench watchdog reports a disabled bench workflow.** It checks that every
  `Bench:` workflow is enabled, and that Bench: Extended has had a scheduled run in
  the last 8 days. Extended problems are filed on the `bench-alert-extended` issue.

## [0.51.1] - 2026-09-30

### Changed

- **Read-only commands run on a box that someone else has locked.** `lager nets`,
  `nets show`, `nets show-script`, `lager hello`, `lager binaries list`,
  `lager debug <net> health` and the net listings of each command group print one
  note naming the holder and continue, for a user lock and a CI lock. Every other
  command still refuses. See the read-only list on the Box Locking page.
- **`lager nets` checks the box lock for an IP address and the default box too.**
  Before, only a saved box name was checked, so `nets delete`, `rename`, `add-all`,
  `set-script` and the other changing subcommands ran under another holder's lock.
- **`DebugNet.flash()` and `DebugNet.erase()` raise `RuntimeError` when J-Link did
  nothing,** as they already did on OpenOCD. A script that called them on a J-Link net
  got the output back and saw a failed flash or erase as success (#617).
- **`DebugNet.connect(halt=True)` raises `ValueError` on a J-Link net.** J-Link has no
  halt-on-connect, and the argument was ignored without a word. Attach a halt-first
  `.JLinkScript` with `connect(script=...)` instead (#514).

### Fixed

- **BLE and BluFi work on a box running Ubuntu Server.** `lager install` installs BlueZ on
  the box host when it is missing and enables `bluetooth.service`, and `lager update`
  does the same for boxes set up before, without a password prompt. The next
  `lager install` on each box asks for the sudo password once.
- **`lager ble` and `lager blufi` say how to fix a box host without BlueZ,** instead of
  printing `The name org.bluez was not provided by any .service files`.
- **`lager debug <net> flash` fails on a J-Link read-back compare failure**
  (`Verification failed @ address ...`, `ERROR: Verify failed.`) instead of printing
  `Flashed!`. On a DA1469x, whose cached compare can report a false failure, only the
  box's uncached read-back (`LAGER_DA1469_UNCACHED_VERIFY=1`) fails it (#617).
- **A `lager nets` change reaches the next `lager debug` command.** `set-script`,
  `remove-script`, `add`, `rename`, `delete` and the Net Manager now drop the CLI's
  cached debug nets for the box, so `flash` and `erase` no longer send the old J-Link
  script for up to five minutes (#604).
- **A `DebugNet.connect()` OpenOCD config override lasts until `disconnect()`.** A
  relaunch with `force=True`, or the self-heal's reconnect, used the net's own cfg
  instead (#514).

## [0.51.0] - 2026-09-28

### Added

- **`LAGER_JLINK_REQUIRE_EVIDENCE=0` for J-Link targets worded differently.** Set in the
  CLI's environment (or a `lager python` script), it stops `flash` and `erase` requiring
  J-Link's evidence lines. A failure line still fails.
- **A failed J-Link flash prints `Diagnosis:` lines.** They list any other J-Link program
  seen on the probe during the flash and, on a DA1469x, whether the target reset during
  programming.
- **`lager debug <net> gdbserver --json` reports `"gdb_port_reachable": false`** when the
  box's gateway cannot tunnel to the GDB server.

### Changed

- **The box runs one J-Link operation per probe at a time.** A second `connect`, `memrd`,
  `reset`, `flash`, `erase` or Net API call waits for the first, and gives up with
  `Debug probe <serial> is busy` (HTTP 503) after `LAGER_PROBE_LOCK_TIMEOUT_S` (default
  300 s). The CLI allows 90 s more for `connect`, `disconnect`, `reset` and `memrd`.
- **`lager debug <net> gdbserver` exits 0 on a box whose gateway cannot tunnel.** It starts
  the GDB server, warns that no debugger on this machine can reach it, and prints no
  address. In 0.50.2 it exited 1, even with `--no-tunnel`.

### Fixed

- **`lager debug <net> flash` no longer reports `Flashed!` when J-Link programmed
  nothing.** A failed RAMCode download (`Failed to download RAMCode!`), a probe that
  another client held, or a J-Link that left no evidence of a flash now exits 1 with
  `Flash failed:`. On a DA1469x the box no longer resets the target after a failed program.
- **`lager debug <net> erase` no longer reports `Erase complete` when J-Link erased
  nothing.** It now needs J-Link's `Erasing done.` line, and fails on a probe that another
  client held.
- **A JLinkExe that exits under the box is an error, not silence.** It used to return no
  output, or fail with `generator didn't yield`; it now fails with `JLinkExe exited ...`
  and the last line JLinkExe printed.

## [0.50.2] - 2026-09-24

### Added

- **`lager debug <net> gdbserver` works on a box behind an authenticating gateway.**
  Such a box does not open its GDB port to the network, so the command now tunnels it
  through the gateway to `localhost` and stays in the foreground until Ctrl-C. Connect with
  `target remote localhost:2331`. On a plain Lager Box the command behaves as before.
  `--local-port` selects a different local port, and `--no-tunnel` returns without a tunnel.

## [0.50.1] - 2026-09-23

### Fixed

- **An `i2c` or `spi` net whose instrument is a bare `LabJack` is refused instead of
  driving the T7.** On a Lager Box with a LabJack U3 and a T7, such a net sent its
  traffic to the T7 and reported success. `lager i2c`, `lager spi` and
  `Net.get(..., NetType.I2C)` or `NetType.SPI` now say the name matches no LabJack
  model and list `LabJack_T7` and `LabJack_U3`, as `gpio`, `adc` and `dac` nets
  already did.

## [0.50.0] - 2026-09-23

### Added

- **The nightly bench run now proves `lager uart` actually moves data.** The uart
  suite gained a device round-trip section that drives a live ESP32 peer through
  the CLI, WebSocket and box bridge, asserting `PING`/`PONG`, an echoed per-run
  token, an advancing device-side counter, and a clean net release on exit. Its
  other fourteen sections only exercise argument parsing and net bookkeeping, so
  a `lager uart` that connected and transferred nothing would have passed all of
  them. The suite is also wired into the nightly (`integration-tests.yml`), where
  it had never run at all. Firmware and flashing instructions are in
  `test/assets/uart_ci_peer/`; the section skips itself on benches with no peer
  attached, and fails rather than skips when the CLI will not open the session.
- **The uart suite's own defects are fixed, so it gates the nightly at zero
  failures.** It had been failing 8 of 74 checks, none of which were faults in
  `lager uart`: five asserted the presence of flags the command does not have,
  the net-creation checks called `lager nets create` (not a command, so they
  failed and then recorded a pass anyway), device detection did not recognise
  CP210x adapters and quietly downgraded whole sections to no-op passes, and two
  checks grepped a table that wraps long net names across two lines. Creation
  failures now report the box's own message instead of a bare red mark, deletes
  pass `--yes` so a run cannot block on an invisible confirmation prompt, and
  duplicate-net rejection is asserted deliberately rather than tripped over.
- **The nightly creates the UART peer net itself if the bench has lost it.**
  Rebuilding a box's nets with `delete-all` + `add-all` wipes named nets, which
  for this one would have meant the round-trip section skipping and the night
  staying green while testing no data path at all. The run now heals the net,
  and on a bench with no serial adapter it says so as a warning rather than
  passing a silent skip off as coverage.
- **`lager debug <net> flash` and `erase` take an erase range, with
  `--erase-start` and `--erase-size`.** On both backends the pair replaces the
  fixed 1 MiB from `0x16000000` on a DA1469x (and the `LAGER_ERASE_RANGE`
  script line) or the full chip erase elsewhere; `--erase-size` accepts `2M`
  or `0x200000`. The CLI prints the range the box erased, refuses the options
  on a box older than this release rather than let it erase its default range,
  and `DebugNet.erase(start, length)` takes the same pair.
- **`lager debug <net> health` lists the debug service's `features`**, so a
  box's support for `--erase-start` and `--erase-size` is visible without
  trying them; a box that predates the list prints `none reported`.
- **`GET /bench` on the box and `lager bench export`: the bench manifest.** One
  versioned JSON document with the nets and their metadata, the instruments
  detected on the box, the DUT context, the capability graph and the API
  reference key for each net, with a content hash as its `ETag`. A client that
  keeps a copy of many boxes fetches it in one request and gets `304` while
  nothing changed; `/status` advertises it as `capabilities.benchManifest`.
- **`lager nets describe --dut-connection` and `--test-hint`.** Two more fields
  on a saved net: where the net lands on the DUT, and one-line advice for a test
  author. The MCP tools, `/status`, the manifest and the per-net metadata
  endpoint all carry them, so a control plane that keeps these fields per net
  round-trips them instead of getting a 400.
- **The box image carries its license notices.** `/usr/share/licenses/lager/`
  in the container holds Lager's `LICENSE` and `NOTICE`, a `THIRD_PARTY.md`
  manifest of the vendor software in the image, and the notice files of each
  Python package under `pip/`.

### Changed

- **Every MCP tool reply carries `box_id`**, the control and exec tiers included,
  so a client that talks to several boxes through one session can tell the
  replies apart. A box with no `/etc/lager/box_id` file and no `LAGER_BOX_ID`
  is named by its hostname instead of an empty string or `unknown`.
- **`get_test_example` returns the curated snippet for each of the pattern's net
  types and a link to the full example in the repository.** The example scripts
  were never in the box image, so on a box the tool returned no script content.

### Fixed

- **`discover_bench` lists the instruments on the box.** It always answered an
  empty list because the bench was loaded from files and nothing read the USB
  inventory. The inventory now comes from a scan that runs at most once a minute,
  and only when an agent asks.
- **`plan_firmware_test` gives a solar net an API reference and a plan phase.**
  The net-type knowledge lived in four tables that had drifted apart; there is
  now one, checked against `NetType`.
- **The MCP server never pairs a new bench with an old capability graph.** A
  reload triggered by `lager dut edit` or `lager nets describe` published the two
  in sequence, so a request in flight could read one of each.

## [0.49.0] - 2026-09-18

### Added

- **`lager box-config mcp-token`: an optional bearer token on the box MCP
  server.** `enable` makes port 8100 answer only a request that carries
  `Authorization: Bearer <token>`, and shows the token one time. `rotate`,
  `disable` and `status` manage it, and it takes effect with no restart. The
  token is off by default, so a box that does not enable it behaves as before.

### Changed

- **The `lager-cli` sdist no longer contains test files.** The CLI tests moved
  from `cli/tests/` to `test/unit/cli/`, so the copy of `cli/` on a box no
  longer carries them either.
- **`lager exec` starts a container in a CI job that declares no container.**
  It used to run the command in place in any GitHub Actions, GitLab CI, Drone
  or Bitbucket job, which on a job with no `container:` meant the runner's own
  filesystem and toolchain rather than the devenv image. Hosted runners have
  Docker, so the container path works there; set `LAGER_EXEC_IN_PLACE=1` to
  keep the old behavior on a runner that does not.
- **`lager install` asks for the sudo password one time on a fresh box, and not
  at all on a box that is already installed.** It wrote its two sudoers files in
  separate sessions, and two later steps ran commands that no sudoers rule
  granted, so each one asked again. One session now does all of it, and install
  skips that session when the grants on the box are current. A fresh box without
  Docker is asked twice. `lager update` is unchanged.
- **`lager install` sets the owner of `/etc/lager` with a root-owned script.**
  `/usr/local/lib/lager/etc_lager_perms.sh` replaces a `sudo find` and a
  recursive `sudo chown`. For a symbolic link under `/etc/lager`, it changes the
  owner of the link and never of the file the link names. `lager uninstall
  --all` removes the script.

### Removed

- **The `lager-cli[mcp]` extra.** Nothing in the CLI imports the MCP SDK: the
  server is box-side code the wheel does not ship, and the `lager-mcp` console
  script went in v0.37.0. `pip install lager-cli[mcp]` installed a dependency
  the CLI never used. The box image's own requirement is unchanged, so the MCP
  service on a box is unaffected.

### Fixed

- **`lager ssh-setup` and `lager update` no longer report a registered key as
  unregistered.** On a box whose key directory a control plane owns, the write
  that files the key there cannot succeed, and both commands read that failure
  as proof the key was outside the control plane's management. They now ask the
  box whether the key is already in its key directory, and say nothing when it
  is.
- **`lager scope NET trigger i2c`, `uart` and `spi` accept their defaults and
  every value they offer.** The I2C trigger no longer refuses its default
  `--direction read_write` or `ack_miss`, its `--data-width` is 1 to 5 bytes
  (default 1), and `--data` and `--address` are read as hex. `--clk-slope`
  now sets the clock edge, the UART `error` and `cerror` conditions reach the
  scope, and `stop`, which the MSO5000 does not have, is no longer offered.
- **`lager logic NET trigger pulse` accepts `gt`, `lt` and `gtlt`.** The
  command refused every value it offered. `trigger i2c --addr-width` no longer
  offers `9`, and `trigger uart --data-width` refuses `9`, as the MSO5000 does.
- **`lager dac` refuses a voltage above 5 V.** It accepted up to 10 V, which no
  supported DAC can output, so the error came from the box instead.
- **`lager debug NET flash --bin FILE,0` programs at address 0.** Both debug
  service clients replaced an address of 0 with `0x08000000`, so a target
  whose flash starts at 0 was programmed at the wrong address.
- **`lager usb NET cycle` exits 1 when the device does not come back.** It
  printed `[OK]` and exited 0 for every result. The box's `/usb/command`
  response also names the result in a new `outcome` field.
- **Several messages in `lager debug`, `lager boxes`, `lager nets state` and
  `lager box-config apply` are corrected.** `lager debug erase` prints
  `Erase failed:` once, a failed pre-erase in `flash` prints the box's error
  instead of an HTTP status line, and `gdbserver` and `disconnect` name OpenOCD
  on an OpenOCD net. `lager boxes` says "1 box needs updating", `nets state`
  names 0.34.0 for an old box, and the host-networking warning links the docs.
- **Every command refuses `--box ""`.** `lager update`, `ssh`, `binaries`,
  `nets`, `box-config`, `arm`, `spi`, `i2c` and `logs` read an empty `--box` as
  no `--box` and used the default box, so `--box "$BOX"` with `BOX` unset ran
  against another box. They now print "Box name cannot be empty", and so do
  `install` and `uninstall`, which named the wrong problem.
- **`lager ssh`, `lager update` and `lager logs` log in as the box's saved
  user.** `ssh` and `update` looked the user up by box name only, so an IP or
  the default box got `lagerdata`, and `logs` always used `lagerdata`. `lager
  logs docker` now says when reading a log size needs passwordless `sudo`.
- **`lager nets add` accepts the Rigol DP832, Keysight E36312A, MCC USB-202,
  J-Link Base Compact and Phidget.** `lager instruments` listed their channels,
  but `nets add` refused every net on them.
- **`lager nets add-batch` saves a record's `params` and refuses keys it does
  not read.** Custom LabJack pins and an FTDI channel were dropped without a
  word. The command now checks them, the role and the address as `nets add`
  does, and saves nothing if any record fails.
- **`lager nets tui` edits the pins of a LabJack U3 net, and `nets add` refuses
  a U3's FIO0-FIO3 as custom pins.** The pin editor offered only T7 pins and
  defaults, and the box refused FIO0-FIO3 only at the first transfer.
- **`lager boxes` asks a gateway auth server for a token once, not once per
  box.** A gated fleet shares one auth server, but the listing resolved a
  token for every box in turn, so a server that was not answering charged the
  full timeout again for each one before the table appeared. A connect
  timeout also charged that timeout twice, because it was retried.
- **`lager boxes` reports a box whose stored session cannot be read as
  `error`.** An unreadable or corrupt `~/.lager_gateway_auth` either ended
  the command with a traceback or killed one box's probe, listing that box as
  `no response` -- what a powered-off box shows. A slow auth server no longer
  blocks unrelated boxes either: the refresh holds its own server's lock
  rather than the lock over the whole file.
- **`lager boxes` no longer ends a login session when it stops waiting on a
  box.** The auth server issues a new refresh cookie before the reply
  carrying it is stored, and the command could exit inside that window. The
  next command then sent the superseded cookie and asked for a new
  `lager login`.
- **`lager exec` checks for a real container, not just for CI variables.** It
  reads `/.dockerenv`, `/run/.containerenv`, the `container` variable and the
  cgroup of process 1, and it says which path it took when a CI job declares no
  container.
- **`LAGER_EXEC_IN_PLACE` chooses that path without changing box locking.**
  `LAGER_CI_OVERRIDE` still works for `lager exec`, but it also turns off CI
  detection for every other command: the lock holder becomes a plain user name
  and the collision wait drops to zero. The new variable affects `lager exec`
  alone, and `lager exec` now names that cost when it sees the old one.
- **A clamped LabJack U3 clock is reported to whoever asked for it.** `lager
  spi NET config` and `lager i2c NET config` wrote the warning to the box's
  own log, which no user reads, and a one-shot flag meant even that appeared
  once per box process. The box now returns it and the CLI prints it, for
  every caller.
- **`lager spi NET config` and `lager i2c NET config` stop naming a request
  nobody made.** A net with no stored frequency took a 1 MHz default for SPI
  or 100 kHz for I2C, which a U3 cannot reach, so the output read
  `(requested 1000000Hz)`. The clause now appears only when a frequency was
  passed or stored.
- **`lager dac NET` reads back the last value written after a `lager python`
  run.** The box releases its direct-USB drivers before every script, and the
  U3 DAC's record of its own output went with them, so a read failed with
  "has no readback" on a pin that was still holding its voltage.
- **An install as a second login user no longer fails at the SSH key sync.**
  `start_box.sh` kept its key-poller PID in one fixed path under `/tmp`, which
  is sticky, so a file written by another login user could not be removed. The
  script exited there under `set -e`, after the old containers were gone,
  leaving the box with nothing running. The path is now per user, and a
  failure to read or write it warns instead of ending the install.
- **`LOCAL_ADDRESS` names an address the box actually has.** It was fixed at
  `172.18.0.10`, the container's address on lagernet, so under `lager
  box-config network-mode host` a script that bound to or advertised it used
  an address on no interface. It is now read from the routing table when a
  script is launched, and an explicit `LOCAL_ADDRESS` in the box config still
  wins.
- **`lager box-config apply` allows a box that freed port 9000 with
  `LAGER_DISABLE_UART_SERVICE`.** The host-network pre-flight checked both
  control ports whether or not the box published them, so a listener on 9000
  that was never Lager's refused the apply. A refusal over a held port also
  stops calling the other listener a gateway, which it need not be.
- **Contributor notes are no longer published on the docs site.** `STYLE.md`,
  `TRANSLATION.md` and the files under `docs/reference/` were live at
  `docs.lagerdata.com`, because leaving a page out of `docs.json` removes it
  from the navigation and not from the build. They are excluded now, and
  `tools/check_docs.py` fails on a docs file that is neither listed nor
  excluded.

## [0.48.1] - 2026-09-16

### Added

- **`lager dut add-doc` can point at a document in an external document store.**
  `--external-id` and `--external-url` record where it lives, and agents look for
  a `repo_path` under `~/.lager_dut_docs/` when the project does not have it. A
  reference with no location is now skipped, with a warning, when the box's MCP
  server loads `bench.json`.
- **`LAGER_MCP_NO_PUBLISH` keeps the MCP port off the host.** Set it with
  `lager box-config env set LAGER_MCP_NO_PUBLISH=1` and apply the config, and the
  box stops publishing port 8100 while every other port stays published. The MCP
  server still runs inside the container, and the variable has no effect in
  network mode `host`.

### Fixed

- **`lager ssh-setup` and `lager update` no longer install their own key on a box
  a control plane manages.** That control plane installs the key of every user it
  grants, so a key added here is one it does not know about and cannot revoke.
  Both commands now use the key that is already on the box, and say which one.
- **A box you have no access to asks for a grant, not a password.** `lager
  ssh-setup` against such a box tells you to ask an admin for access in the
  control plane. A key installed to reach the box is taken back out.
- **A box that refuses passwords no longer reports a wrong password.** Both
  commands ask the box's SSH server what it accepts before they offer to install
  a key, so a box with password authentication off says that, instead of blaming
  the password you typed.
- **The DA1469x flash-loader error names a command that exists.** It said to run
  `lager box ssh <box>`; the command is `lager ssh --box <box>`.

- **`lager debug SWD flash` and `lager debug SWD erase` work again on a DA1469x.**
  The RAM-resident flash loader was entered with the Thumb bit clear, so the core
  faulted on its first instruction and locked up, and the failure was reported as
  "flash_loader boot (fl_state==1): timed out after 10.0s" three times over. The
  loader is now entered in Thumb state, and a core that locks up on entry says so
  instead of being retried.
- **`lager dac`, `lager adc`, `lager gpi` and `lager gpo` name the supported
  instruments when they refuse a net's instrument.** A bare `LabJack`, which names
  no model, and a `LabJack_T4` or `LabJack_T8`, which no driver supports, now get
  an error that lists the models the net can use.
- **Ending a `lager uart` session no longer logs a read error on the box.** A read
  that fails because teardown closed the port is not reported, and a session that
  `lager uart --force` displaces is told that another client took the net.
- **`UARTNet.connect()` honors `timeout` and accepts pyserial's `N`, `E`, `O`, `M`
  and `S` parity.** An unknown parity now raises `ValueError` instead of opening the
  port with no parity.
- **`lager uart --force` warns when the box is too old to release a session, and the
  in-use hint names the net that holds the device.** `lager uart --sessions` no
  longer takes the box lock, so it works while another user holds the box.
- **`lager boxes unlock` releases a lock that the CLI already counts as yours,
  without `--force`.** This includes the auto-lock that an earlier step of the
  same CI job left, and a lock that another tool took under your email. The box
  releases a lock only for the exact holder string it stored, and unlock sent
  your plain user name. Unlock now reads the lock first and sends the stored
  holder. The new `--user` option names the holder of a lock recorded under a
  different name. A `ci:generic:<host>` lock, a scope that every job on that
  host shares, still needs its exact holder or `--force`.
- **A CI job uses a lock that `lager boxes lock` reserved under the runner's
  user name, instead of waiting on it.** The pre-command check counted that
  lock as the job's own, but the acquire compared CI scopes only, so the job
  waited for `LAGER_LOCK_WAIT` (1800 seconds in CI) and then exited 1. Every
  lock comparison now uses one rule. That rule also counts a holder that
  another tool writes as `<origin>:<id>:<name>:<email>` as yours when your
  user name is that email.
- **A resumed lock stays renewed while the command runs.** A command that
  resumed a lock left by an earlier process of the same job sent its own holder
  on each heartbeat. The box refused every renewal, so the lock could expire
  mid-command and another job could take the box. The heartbeat now sends the
  holder that the box stored.
- **A `LAGER_LOCK_WAIT` that is not a whole number warns and keeps the default
  wait.** It gave `0` even in CI, so a job that should queue for the box failed
  on first contact.
- **A `lager update` that changes nothing leaves `/etc/lager/ref` alone.** The
  file was rewritten with identical content on every run, which moved its
  timestamp. That timestamp is the only record of when the deployed ref last
  changed.
- **A failed version write no longer leaves the box without a container.**
  `lager update` wrote `/etc/lager/version` before it started the new
  container, and exited when that write failed, so an unwritable file took the
  box out of service. It now starts the container first and records the version
  after.
- **The box's build hash no longer depends on the login user's home
  directory.** The same code hashed differently under two accounts, so the
  first `lager update` after a login-user change rebuilt an image that had not
  changed.
- **`lager install` no longer grants passwordless sudo for writing
  `/etc/lager/version` and `/etc/lager/ref`.** Both files are written without
  sudo, so those grants had no caller. A box keeps its existing rules until it
  is provisioned again.
- **`lager install` no longer restarts Docker when the DNS configuration is
  unchanged.** The install step wrote `daemon.json` and restarted Docker on
  every run, and a restart takes down every container on the box, including
  containers lager does not manage and cannot bring back. It now compares the
  staged file with the current one and skips both the write and the restart
  when they match.
- **A box image that an install replaces is reclaimed by that same install.**
  The deploy removes dangling images before it pulls or builds, but the image
  being replaced goes dangling only after the new one is tagged, so about 3 GB
  stayed on disk until the next install. The deploy now prunes a second time
  once the new container runs.
- **`LAGER_BOX_IMAGE_PULL` means the same thing to `lager install` and
  `lager update`.** `false`, `no` and `off` left the install pull on while
  turning the update pull off. Both commands now read `1`, `true` and `yes` as
  on and every other value as off, in any letter case. Only the default still
  differs: install uses a pre-built image for a release tag, and update does
  not.
- **A modprobe.d blacklist that a release changes is deployed by the update
  that ships it.** `lager update` compared the installed file against the
  source tree as it was before the checkout, reported `OK (already current)`,
  and installed the new file one release late. It now re-reads that state
  after the checkout, as the udev step does.
- **`lager install --timeout 0` holds a lock that does not expire.** An
  unbounded deploy asked for no expiry and received the default 1800 seconds,
  so the lock could lapse while the build still ran and another job could take
  the box. Such a lock has no expiry time to clear it after a hard kill, and
  `lager boxes unlock` releases it.
- **`lager update --check` exits 2 when it cannot determine the state of the
  box.** An SSH timeout, an unanswered probe, a box directory that is not a
  checkout, a failed fetch, and a box another holder locked all exited 1,
  which is also the code for "this box needs an update", so a CI gate could
  not tell the two apart without matching on the output text. A run without
  `--check` still exits 1 on failure.

## [0.48.0] - 2026-09-15

### Added

- **`lager nets add --interface` picks the FTDI channel for a `gpio`, `i2c` or
  `spi` net.** It refuses a channel that the part does not have for that net
  type, for example I2C on channel C of an FT4232H.

- **The docs site has a Simplified Chinese language selector.** All 118
  publishable pages have a translation under `docs/source/zh/`, and release
  notes stay in English only. A language lists only the pages translated for
  it, so an untranslated page is absent rather than a 404.

- **`tools/check_translations.py` fails the docs build on a stale, incomplete
  or hard-wrapped translation.** `docs/translations.json` records the SHA-256
  of each English source page, and `--completeness` compares headings, list
  items, fenced blocks and table rows. `--reflow`, `--relink` and `--record`
  join wrapped lines, retarget links and stamp an updated page.

- **`docs/TRANSLATION.md` sets the terminology between languages.** Commands,
  flags, net names, error strings and the nouns `Lager Box` and `Net` stay in
  English.

- **`lager boxes` shows each box as it answers, instead of after the slowest
  one.** All boxes are queried at once, and on a terminal the table fills in
  as replies arrive. `Ctrl+C` stops the wait, keeps whatever answered and
  marks the rest `cancelled`; piped output is unchanged.

### Changed

- **`lager install` and `lager update --pull` download only the box image
  layers that a release changed.** The release workflow now keeps its build
  cache in the container registry, where the next release can read it. The
  first pull of this release is still a full download, because this release
  fills the new cache.
- **The `lager-cli` wheel contains no third-party code.** The CLI's HDLC
  framing computes its CRC with `binascii.crc_hqx`, so the vendored PyCRC copy
  and the `cli.vendor` package are gone. The wheel and sdist now ship the full
  Apache License 2.0 text.

### Fixed

- **A gated box's first `lager boxes` reports its real version rather than `no
  response`.** First contact with a box behind an auth gateway is retried
  transparently, and that retry ran on a fixed 30 second budget regardless of
  the caller's own. The retry now inherits the budget of the request it
  replays, so it can no longer outlive the caller's deadline and leave an
  answering box labelled as silent.
- **FT2232H and FT4232H `gpio`, `i2c` and `spi` nets open the part and channel
  that they name.** The I2C and SPI box dispatchers refused both parts, and
  `lager gpi` and `lager gpo` opened every FTDI part as an FT232H on channel A.
- **`lager nets add` accepts a second `debug` net on another channel of an
  FT2232H or FT4232H**, such as `STM32F4x@A` and `NRF52840_XXAA@B`. It refused
  any second debug net on the address, although `add-all` and the TUI allowed
  one per channel.
- **A DA1469x flash or erase no longer fails when the flash_loader does not
  start.** The box reruns the whole loader bring-up up to three times on a
  readiness timeout, and the progress output names each failed attempt. Any
  other loader error still fails on the first attempt, and no timeout changed.
- **`lager install` reported a version that it did not write.** When the write
  to `/etc/lager/version` failed, `lager hello` showed the previous release, and
  install still printed success. Install now records the version, ref and build
  hash without `sudo`, checks each write, and exits with an error that names the
  manual fix.
- **`lager install` stopped the box before it downloaded the box image.** It now
  pulls a release's pre-built image while the old containers keep running. When
  install builds the image on the box instead, it keeps the Docker build cache
  for the next build.
- **The box's SSH key sync no longer deletes keys inside another key manager's
  marked block in `authorized_keys`.** Two managers that publish from the same
  key directory emptied each other's block on every pass. A loose copy of a
  published key outside any marked block is still dropped.
- **`lager ssh-setup` no longer suggests a sudoers grant on a box that a
  control plane manages.** When key registration fails there, it warns that
  the key lasts only until the control plane rebuilds `authorized_keys`, and
  tells you to register the public key with the control plane.

## [0.47.1] - 2026-09-11

### Added

- **`LAGER_GATEWAY_TOKEN` authenticates a CI job against an access-gated
  box.** Set the variable to a token your auth server minted and every
  request carries it, with no `lager login` step and no password in
  repository secrets. The token outranks any stored session, is never
  refreshed, and nothing is written to `~/.lager_gateway_auth` — so a
  self-hosted runner keeps no credential and no stale box-to-server mapping
  between jobs. If the gateway refuses it, the command stops at once and
  names the server that refused, instead of advising a login that would not
  help. The Rust crate has read this variable since 0.2.0; the Python CLI
  now matches it.

- **The reference docs cover what shipped from v0.40.0 through v0.47.0.** Each
  claim was checked against the v0.47.0 source rather than the release notes.
  New or expanded sections:
  - `lager nets state`, which shipped in 0.34.0 and appeared on no page: state
    strings, the shared 8 s budget, reason codes and their remedy lines, and the
    `--json` fields.
  - The LabJack U3 across the adc, dac, gpi, gpo, spi, i2c, nets, instruments and
    supported-instruments pages: pins and the SPI pin order, the 50-byte transfer
    limit, approximate clock rates, the 0.04-4.95 V DAC range, external I2C
    pull-ups, the refused chip-select options, and the LJM `"ANY"` limitation.
  - `lager box-config`: the `apply` exit codes, every refusal of the host-network
    pre-flight, `network-mode show` output, switching back, `pip import-legacy`,
    and `LAGER_DISABLE_UART_SERVICE`.
  - DA1469x flash and erase on both debug backends; `DebugNet.connect()` errors
    and backend-specific parameters; `erase` and `flash` failure output and exit
    codes.
  - `lager uart --sessions` and `--force`; `lager usb cycle` verdicts per hub;
    `lager webcam snapshot`; `lager exec` inside a CI job and
    `LAGER_CI_OVERRIDE`; robot-arm detection and `LAGER_ARM_PROBE`.
  - `/etc/lager/ref`, `update --check` exit codes, the install deploy timeout,
    the pre-built image rules for install and update, the host CLI, how a
    command recognizes its own lock, `setup_battery()`, and where the box
    services write their logs.

### Fixed

- **`lager install` no longer hangs for two minutes at the end and no longer
  garbles the terminal.** The step that records the deployed version and ref
  forced an SSH pseudo-terminal and, when its `sudo` was not passwordless,
  waited on a password nobody could type until a 120-second timeout — and the
  killed pseudo-terminal left the local shell in raw mode, staircasing every
  line printed afterwards. The writes now run under `BatchMode` with a short
  timeout, so an ungranted `sudo` fails immediately and cleanly. The box's
  sudoers grant also now covers `/etc/lager/ref` (it only covered
  `/etc/lager/version`), so on a properly provisioned box the write simply
  succeeds.

- **`lager install` and `lager update` no longer take ownership of the SSH key
  directory** (`/etc/lager/authorized_keys.d`). The permission repair that
  makes `/etc/lager` writable for the box-config renderers used to `chown -R`
  the whole tree, sweeping the key directory into the container's ownership —
  which, on a box that runs untrusted code, could let that code authorize its
  own SSH key. The repair now skips that one directory and leaves its
  ownership as it found it.

- **`lager install` and `lager update` no longer abort on a box whose clone
  holds a divergent tag.** A box cloned before a tag was re-created upstream
  keeps that tag at the old object, and an unforced `git fetch` refuses it
  ("would clobber existing tag") with a non-zero exit. The install's fetch
  sits in an `&&` chain under `set -e`, so the deploy died at
  *[5/8] Deploying Box Code* — and stayed dead, because every later attempt
  fetched the same way; the only way out was to force-fetch on the box by
  hand. Both fetches now force. Origin is authoritative for a checkout that
  the very next commands `git reset --hard` and `git clean -fd`.

- **`lager arm set-acceleration` set travel acceleration to the retract value.**
  It sent `M204 P T T`, and the arm firmware reads retract acceleration from `R`,
  so retract acceleration was never set. The command and
  `Dexarm.set_acceleration()` now send `M204 P T R`.
- **`lager arm read-and-save-position` asks for confirmation.** The command sends
  `M889`, which replaces the stored calibration of the arm with its current pose.
  Pass `--yes` to skip the prompt.
- **An arm net opens the arm that it names.** `lager nets add-all` records the USB
  serial number of the arm only in the net address, and the box ignored it and
  opened the first `0483:5740` serial device. Other STM32 boards use that USB ID.
- **`lager arm` works again after the USB connection to the arm drops.** Before,
  every command failed until the box hardware service restarted. Now the next
  command opens the port again, and `position` retries once.
- **An instrument scan no longer breaks a running `lager arm` command.** The scan
  sent `M105` to an arm that a saved arm net uses, and the arm reply could go to
  the scan. The scan now lists that arm from its USB serial number without a
  probe.
- **`lager arm move` and `move-by` refuse a timeout longer than 25 seconds.** A
  longer move outlived the 30-second limit on a box hardware call, and the box
  hardware service restarted.
- **`Dexarm.move_to()` and `move_relative()` check the workspace bounds.** They
  raise `OutOfBoundsError` and send nothing, as `lager arm` does (#518).
- **`lager arm --box` lists arm nets without locking the box.**
- **`lager arm go-home` and `Dexarm.go_home()` wait for the arm to reach home.**
  They returned after half a second, while the arm could still be moving. Now
  they return when the arm firmware reports that the move is done.
- **`lager arm move` and `move-by` refuse an arm on firmware older than V2.1.4.**
  Rotrics swapped the X and Y axes in V2.1.4, so on older firmware a move turned
  the arm to the side. The error tells you to update the firmware. `position` and
  `go-home` still work.
- **A move before the arm is homed fails at once.** After power-on the firmware
  ignores motion until `go-home` runs, and the move timed out after 15 seconds
  with a message about an obstruction. Now it raises `NotHomedError`.
- **A move that times out no longer blames the workspace bounds.** The bounds
  are checked before a move is sent. The error now says that the arm did not
  arrive, and that a long move can need a larger timeout.
- **`lager arm position` shows the arm error when the arm stops answering.** It
  failed with "hardware service did not respond" after 10 seconds. The box now
  stops a position read after three attempts of 3 seconds each.
- **Four pages said the host firewall limits the Lager ports to the VPN.** On the
  default network, Docker publishes those ports ahead of the host firewall, as
  `SECURITY.md` states. The install, update, setup and architecture pages now say
  so and link the Security Model. `update.mdx` also documented a firewall step
  and a script invocation that do not exist.
- **The Logic Analyzer pages said the feature was not available.** The commands
  run. Both pages, and the scope page, now carry one callout for the MSO5000
  triggers and bus decoders that still fail (#418), plus exit codes and valid
  ranges. Examples that cannot run are removed.
- **Examples that could not run are corrected.** `lager debug flash --bin` takes
  `FILE,ADDRESS`, not `ADDRESS FILE`. `lager python --kill` needs the process ID.
  `lager uart` takes a net name, not `/dev/ttyUSB0`. `lager exec` needs `--`
  before extra arguments that start with a dash. `UARTNet.connect()` ignores
  `timeout`. `lager nets add` examples used channel `0` where the box lists
  `I2C0`, `SPI0` or `FIO4-FIO5`.
- **Stale claims are corrected.**
  - pyOCD was listed as a debug backend; J-Link and OpenOCD are the only two.
  - Webcam ports start at 8086, not 8081.
  - `lager usb` commands are case-sensitive, and the `cycle` timing and hub hold
    apply to Plugable docks only.
  - A LabJack U3 supports SPI and I2C.
  - A second role on a Keithley or EA instrument is a notice, not a block, and
    two Acroname hubs of one model both work.
  - The `.lager` defaults are JSON in `~/.lager`, not INI in the project.
  - `lager hello`, `lager boxes`, `lager defaults list`, `lager instruments`,
    `lager logs` and `lager binaries list` sample output matches the CLI.
  - The box runs one `lager` container, not `controller`.
  - The MCP server is read-only only while both opt-in gates are off.
  - Top-level `lager` options are `--version`, `--debug` and `--colorize`;
    `--box` belongs to each command.

## [0.47.0] - 2026-09-10

### Added

- **`lager webcam NET snapshot`** saves one JPEG frame from a running
  stream. The frame comes back over the box's command endpoint, so scripts
  and assistants that only need to look at the bench never have to reach
  the stream's own port or parse the multipart feed. The streamer also
  serves `GET /snapshot` directly for anything already talking to it.
- **Stream origin is recorded.** A webcam stream now remembers which
  surface started it (`cli`, `api`, or another tool) and who that surface
  attributed it to; `lager webcam url` prints it, and other tools sharing
  the box can label streams they did not start.

- **`lager spi` and `lager i2c` now work against a LabJack U3.** A U3 can now
  host `spi` and `i2c` nets, which means it covers every role the T7 does.

  As with `adc`/`dac`/`gpio`, this is a second driver stack rather than an
  extension of the existing one. The T7 reaches both protocols through named
  Modbus registers over LJM, and LJM does not talk to the U3 at all. A U3 has
  one low-level extended command for each -- `0xF8/0x3A` for SPI and
  `0xF8/0x3B` for I2C -- reached through LabJackPython over the Exodriver, both
  already in the box image. They need U3 hardware version 1.21 or greater. The
  T7 paths are untouched and the two families can share a box.

  Differences from the T7 that are visible to a user, and deliberate:

  - **The pins are `FIO4`-`FIO7`, not `FIO0`-`FIO3`.** SPI is `CS=FIO4`,
    `CLK=FIO5`, `MISO=FIO6`, `MOSI=FIO7`; I2C is `SDA=FIO6`, `SCL=FIO7`. Those
    are LabJackPython's own defaults and what LabJack's wiring diagrams show.
    Note the SPI span runs CS/CLK/**MISO**/**MOSI** -- MISO before MOSI, the
    opposite of the T7's span. The two spans overlap because every usable `FIO`
    on a U3-HV lives in that one four-pin block; the pin conflict tracker warns
    if a single script drives both. A net asking for `FIO0`-`FIO3` is now
    refused when it is created, naming the pins that work, rather than being
    accepted and failing at first use on hardware.
  - **A transfer is at most 50 bytes**, and an I2C transaction at most 50 bytes
    out and 52 back. These are the commands' own limits and are not the T7's 56.
  - **Clock speed is approximate, and is never rounded up.** Neither part takes
    a frequency: both take a delay count. SPI reaches about 5.4 kHz to 71 kHz
    and I2C about 10 kHz to 150 kHz; a request outside the reachable range is
    clamped with a warning naming what was used, as on the T7. `config` reports
    the rate the hardware settled on rather than the one requested, and names
    the request alongside it when the two differ.

    The SPI figures are measured, not taken from the datasheet. LabJack
    publishes `Frequency = 1e6 / (10 + 10 * (256 - SPIClockFactor))` with 0
    meaning the maximum, but a U3-HV on hardware 1.30 / firmware 1.24 does not
    behave that way: the byte is a plain delay count, 0 fastest and higher
    values monotonically slower. The published formula makes a wire value of 1
    the *slowest* setting, which would put a 50-byte transfer at about a
    second; it measures around 6 ms. The driver therefore models the period as
    affine in the wire byte, the same shape the I2C delay count already used.
    Those two constants come from timing transfers on one unit, so they
    describe effective bit rate rather than the SCK pin rate.
  - **`cs_active="high"` and `keep_cs=True` are refused, not ignored.** The
    firmware's `AutoCS` drives CS low for the transfer and releases it at the
    end; there is no polarity bit and no hold bit. Both errors name the way to
    get the behaviour: `cs_mode="manual"` plus a `gpio` net driving CS, which
    holds it across as many transfers as you like.
  - **I2C needs external pull-up resistors.** A U3 has none at all -- 4.7k to
    VS on both `SDA` and `SCL` is the usual choice. Without them every address
    NAKs, so a scan returns nothing and looks exactly like an empty bus.

  Two details of the vendor library are load-bearing and easy to get backwards,
  so they are called out here for anyone reading the drivers:

  - **`u3.spi()` does not trim its own reply and `u3.i2c()` does.** An
    odd-length SPI transfer is padded with a byte and the response comes back
    at the padded length, so the driver trims it; handing the library's list
    straight back would grow a phantom trailing byte on every odd transfer.
    Its I2C sibling already trims, so doing the same thing there would lose a
    byte instead.
  - **I2C `AckArray` is numbered from the end of the transfer.** Bit 0 is the
    *last* data byte and the address byte is the highest bit, at index `n` for
    an `n`-byte write, so the address bit moves with the transfer length -- it
    is bit 0 only during a scan, which writes no data at all. A partially
    acknowledged write therefore produces a non-zero value, and a check written
    as "no ACK means zero" would call it a success and silently drop the bytes
    the device refused. Writes and reads now verify every acknowledgement and
    name the first byte a device rejected.

  Pin mode is handled the way the existing UD drivers handle it: the
  analog/digital mux is whole-device state, so it is set through the handle
  manager under its lock before every transaction and never written from inside
  a driver. Setting the SPI command's `DisableDirConfig` is not a substitute --
  that sets each line's direction, which is a different register.

- **The box container's docker network is now a per-box setting.** `lager
  box-config network-mode set host` runs the container with `--network host`
  instead of the default `lagernet`; `unset` returns it to the default. Nothing
  changes on a box that does not set it.

  This exists so the box's Bluetooth adapter is reachable from inside the
  container. Linux `AF_BLUETOOTH` sockets are scoped to a network namespace --
  the kernel registers that address family only in the initial one -- so `hci0`
  is invisible on `lagernet` however the container is privileged, and raw-HCI
  tooling cannot run there. Confirmed on a box with the shipping image: the
  same image with the same `--privileged`, differing only in `--network`,
  answers `hciconfig -a` with "Address family not supported by protocol" on
  `lagernet` and reports the adapter up on `host`. `lager ble` is unaffected in
  either mode, because bleak reaches the host's `bluetoothd` over the mounted
  D-Bus socket rather than opening a Bluetooth socket of its own.

  Two consequences of `host` are worth stating, since neither follows from the
  command. Published ports are not published on host networking, so the host
  firewall governs the box's ports where Docker's forwarding rules previously
  bypassed it. `secure_box_firewall.sh` allows those ports **per interface** --
  `lo`, `docker0`, `tailscale0` when present, and one named with
  `--corporate-vpn` -- and denies them elsewhere, so a box reached over any
  other route stops answering the moment its ports stop being published. And
  the container shares the host's `bluetoothd`, so anything wanting exclusive
  control of the adapter contends with it.

  Because both of those can strand a box, **`apply` checks before it switches
  and refuses when the switch would cut the operator off.** It reads the
  interface the operator's own connection arrives on -- from the live SSH
  connection, so it holds for any VPN rather than only the one the firewall
  script knows by name -- and confirms the control-plane ports are admitted
  there. It reads the rules in the order ufw applies them, so an allow listed
  behind a deny for the same port does not count. It never opens a port
  itself: whether Lager's control plane belongs on a LAN is a security
  decision, not a side effect of a Bluetooth feature. A refused apply changes
  nothing; `--skip-host-network-check` overrides it.

  **Only `apply` makes the switch.** `start_box.sh` renders the config on every
  container start, so without this a refused `apply` left `host` in the config
  for the next `lager update` to apply unchecked. Any other start now keeps the
  network the last successful `apply` recorded and prints that the switch is
  pending, while a return to `lagernet` needs no check and happens from any
  start. `apply --skip-restart` refuses a pending switch to `host`.

  The check reads ufw with `sudo -n ufw status`, which Lager does not grant. On
  a box where sudo asks for a password, `apply` refuses, names that command, and
  prints the one sudoers line that lets the check run, to add with
  `sudo visudo -f` to a sudoers file of the operator's own.

  The commands it prints use `ufw insert`, not a plain `ufw allow`.
  `secure_box_firewall.sh` writes its per-interface allows first and a blanket
  `deny <port>/tcp` last, and ufw matches the first rule that applies, so an
  appended allow sits behind that deny and never takes effect. Position 1 is
  ahead of it whatever else the box carries. Each insert is preceded by a
  delete, because ufw skips a rule it already holds and would otherwise
  silently no-op for anyone who had already tried appending one.

  It also refuses on a box fronted by a port-publishing gateway, where the
  container would bind ports the gateway already holds and fail to start. A
  port counts as taken only when something other than the lager container holds
  it: the container publishes 5000 and 9000 on any ordinary box, and `apply`
  stops it before starting the replacement, so its own ports are not a
  conflict.

  The recovery path is in-band. `network-mode set|show|unset` and every step of
  `apply` fall back to SSH when the HTTP path cannot reach the box, so a box
  that has already been switched can still be switched back. The post-bounce
  readiness check asks the box from inside the container rather than over a
  route the switch may just have closed, and polls for the same deadline the
  network check uses. Without those the applied-hash was never stamped, and
  every later `apply` re-bounced the container indefinitely.

  The default is unchanged, and the setting is stored so that it does not
  disturb boxes that never use it: a config sitting at the default writes no
  key, so its hash is byte-for-byte what it was before this release. Without
  that, every box in the fleet would report configuration drift and take one
  pointless container restart on its next `apply`. A box whose lager predates
  the verb is told to run `lager update` rather than shown the dispatcher's
  raw `unknown command`.

### Changed

- **Webcam links work on access-gated boxes.** A gateway can now front the
  stream ports, so `lager webcam start` / `url` print a link that carries
  your sign-in token instead of warning that the stream is unreachable.
  The link stays valid for roughly the token's lifetime (the CLI says how
  many minutes); `lager webcam url` mints a fresh one.
- **Lock holders recorded as `origin:id:name:email`** by other services now
  display as the name in `lager boxes` instead of `name:email` run together.
- `lager defaults add --user` help now says to use the same name you use in
  other tools that lock boxes, so a box locked from either side is
  recognised by both.
- **`lager box-config apply` now exits 3 when the container is up but running
  the previous config.** `start_box.sh` has always separated that from a failed
  bounce, but `apply` collapsed eleven distinct outcomes into exit 1, so a
  script could not tell "the box is fine, your config did not land" from "the
  bounce failed and the container may be down". The three codes are now `0`
  applied, `3` up on the previous config, `1` everything else. Anything that
  tested only for non-zero is unaffected.

### Fixed

- **`lager webcam <net> start` printed a stop command that did not run.** The
  hint at the end of a successful start read `lager webcam stop <net>`, which
  click refuses with `Got unexpected extra argument` — the net name belongs
  before the subcommand, as every other webcam example has it. It also printed
  the box's IP rather than the `--box` label the user typed, as did the
  matching hint after `start-all`. The line a first-time user copies is now
  `lager webcam <net> stop --box <label>`, and a test replays each printed hint
  through the command group so the text and the parser cannot drift again.
- **One dropped debug read no longer aborts a DA1469x flash.** Every step of
  the RAM-resident flash_loader path -- loader boot, ping, erase and each
  program chunk -- waits by polling a word of target RAM through the debug AP
  while the CPU is running, which is exactly where a marginal SWD link drops a
  reply and OpenOCD answers with nothing to parse. The poll loop retried a word
  that read back *wrong* but gave up on a word that failed to read at all, so a
  single dropped reply ended the flash with `OpenOCD mdw 0x... returned no
  values:` while seconds of its own deadline went unused. On one HIL bench with
  known-marginal probe wiring this was ~12% of flash attempts and the only
  remaining source of failure in an overnight suite. A failed read is now
  retried to the deadline like any other, and no timeout was lengthened to do
  it. A link that never answers still fails, and says the read failed rather
  than reporting a last value it never read.
- **Every "add a box" hint printed a command that could not run.** `lager boxes
  add` has required `--user` since 0.29.0, but the hints the CLI prints when it
  cannot find a box still read `lager boxes add --name X --ip Y` -- copy one and
  click rejects it as a missing option. All five hint sites now carry `--user`,
  as do the README, the `lager` file and ssh-setup references, and the MCP guide
  and discovery text an assistant reads to learn the command.
- **The box installer's offer to register the box never worked.** After a
  successful deploy, `setup_and_deploy_box.sh` offers to add the box to the
  `.lager` file in the current directory. That call omitted the required
  `--user` and sent its own error to `/dev/null`, so it failed on every box
  since 0.29.0 and reported only "Failed to add to .lager - you may need to add
  manually". It now passes the login user the deploy already knows, and lets a
  real error through instead of swallowing it.
- **Integration suites carried two competing settings for the box login user.**
  The scripts that register a temporary box when handed an IP address read one
  variable, while the raw `ssh` calls in the same file read another with a
  different default, so exporting a user changed one and not the other. They now
  share a single `SSH_USER`, defaulting to `lagerdata` as it did before 0.29.0
  removed the implicit default, declared once in the test harness.

## [0.46.2] - 2026-09-08

### Changed

- **The OpenOCD flash and erase decision now lives in one module.** 0.46.0 gave
  `DebugNet.flash()` / `.erase()` the DA1469x QSPI flash-loader path the HTTP
  debug service already had, but as a second copy of it: `service.py` and
  `debug_net.py` each decided for themselves whether a target needs the
  RAM-resident flash_loader rather than OpenOCD's `program` / bank erase. A
  second copy is how the Net API came to be missing the path in the first
  place, and the bench that found it passed every by-hand check while its
  automated runs left boards blank. Both paths now route through
  `lager.debug.openocd_flash`, and one predicate,
  `lager.debug.probes.is_da1469x()`, replaces the five inline device-string
  tests that were spread across them.

  Three changes are visible from outside. A loader failure on either path now
  names the step that failed instead of surfacing an OpenOCD tcl traceback, and
  a flash that dies after its erase stage says the board may be left blank. An
  absolute XIP address outside the DA1469x flash window is refused before any
  I/O rather than part-way through. And OpenOCD's generic `program` and erase
  now refuse a DA1469x by name — naming the missing QSPI driver and the module
  that does work — so a caller that bypasses the dispatch gets a sentence
  instead of a ten-second stall and a `startup.tcl` traceback.

  Callers keep passing absolute XIP addresses (`0x16000000`), as on the J-Link
  path. Non-DA1469x OpenOCD targets and the J-Link backend are unchanged. A
  parity test drives both entry points through the real dispatch and asserts
  they issue identical loader calls, and an AST scan of `box/lager` fails the
  build if either grows a private copy.

### Fixed

- **`lager exec` runs the command in place again when the CI job is already
  inside the devenv image.** `exec` used to choose between two runners: `docker
  run` on a developer's machine, and running the command directly under
  container-based CI, on the reasoning that such a job is already in the image
  and has neither a Docker binary nor a socket to start another one with. The
  second runner was lost when the command moved from `cli/exec/commands.py` to
  `cli/commands/utility/exec_.py`; `is_container_ci()` survived the move as
  exported dead code that nothing called. Every `lager exec` in a job container
  has since failed with `Docker is not installed or not in PATH`, which is the
  documented way to run a build under GitHub Actions, GitLab CI, Drone, and
  Bitbucket Pipelines. Nothing caught it because neither runner had a test.

  The command now runs in the job's working directory -- not `mount_dir`, which
  only means something when there is a bind-mount to name. `--env` and the
  `environment` key are applied to it; `--passenv` is satisfied by ordinary
  inheritance. Options that need a container to start (`--mount`, `--volume`,
  `--user`, `--group`) each produce a warning rather than being dropped in
  silence, while the equivalent `.lager` keys stay quiet under `--verbose`,
  since one config file is shared between a developer's machine and CI and
  carrying them is normal. `LAGER_CI_OVERRIDE` still forces the Docker path.

  A Jenkins agent and a bare `CI=true` runner are hosts, not job containers, and
  keep starting a container as before. Anyone on 0.4x whose CI sets the
  container-CI variables *and* has a working Docker will switch from a container
  to in-place execution; that is the pre-migration behavior returning, but it is
  a behavior change on an already-shipped version, not only a fix for people
  still on the older CLI.

## [0.46.1] - 2026-09-08

### Fixed

- **A LabJack U3 no longer offers `FIO0`-`FIO3` as `gpio` channels.** Those four
  pins are the U3-HV's fixed high-voltage analog inputs, wired through the
  high-voltage front end rather than to the digital fabric; no configuration
  bit makes them digital. They were advertised anyway, so `lager nets add`
  accepted a `gpio` net on `FIO0` without complaint and the net then failed at
  first use, on hardware, with the driver's `PIN_CONFIGURED_FOR_DIGITAL` error.
  `lager nets add-all` was worse: it enumerates the advertised list, so every
  box with a U3 gained four nets that could never be driven.

  The scanner reads a USB descriptor, and a U3-LV — whose `FIO0`-`FIO3` really
  are flexible — reports the same product id (`0cd5:0003`). Only an open handle
  knows the variant (`u3.U3.isHV`), and by then the net exists. The whole family
  is therefore treated as a U3-HV. Of the two ways to be wrong, advertising a
  pin that cannot work is the worse one; omitting it costs a U3-LV owner four
  digital lines, and those four pins remain readable as an `adc` net on
  `AIN0`-`AIN3`. The sixteen usable digital lines are `FIO4`-`FIO7`,
  `EIO0`-`EIO7` and `CIO0`-`CIO3`.

  This is deliberately not a setting. An environment variable or a `--force`
  flag would be a knob whose only correct value depends on a variant the
  scanner cannot detect, so it moves the guess to the user without handing them
  anything to decide it with.

  The channel table is box-side, and `nets add`, `add-all`, `instruments` and
  the net TUI all read it over `GET /instruments/list`, so one change closes
  all four. **A 0.46.1 CLI against a 0.46.0 box still sees the old list** —
  update the box to get the fix.

- **A rejected channel now names the ones that work.** `lager nets add` reported
  only that a channel was invalid, which for a U3 user meant a dead end. It now
  lists the valid channels for that role and instrument, and points a `FIO0`-`FIO3`
  attempt at `AIN0`-`AIN3`. `lager nets add-batch` gained the same channel check,
  reporting every bad record at once rather than the first. It stays permissive
  where it has to: a device the scan does not find is not validated, so batches
  that provision absent or bare-IP-addressed hardware behave as before.

  Two paths still accept any channel: the box's `PUT /nets/<name>` and its
  legacy `:5000` twin store what they are given, for every instrument. Nets
  created before this release also survive untouched — they still list, and
  still fail at use with the driver's message, which remains the check that
  sees the real device.

## [0.46.0] - 2026-09-04

### Added

- **`lager uart --sessions` and `lager uart <net> --force`.** A held UART net
  had no recovery path: the error named the conflict and stopped there.
  `--sessions` lists which nets are held, whether each holder's client is still
  connected, and whether its reader is running; `--force` releases the holder
  before connecting. Backed by `GET /uart/sessions` and
  `DELETE /uart/sessions/<netname>` on the box, and modelled on the box lock's
  existing `lager boxes unlock --force`. The "already in use" error now names
  the take-over command, including the `--box` the user typed.

  Against a box too old to serve the endpoints, `--sessions` says so and
  `--force` warns rather than failing obscurely; the routes are additive, so a
  current box keeps working with an older CLI.

- **The box serves its net and box metadata over HTTP, so the control plane can
  sync it.** New `GET|PUT /nets/<name>/metadata` (a net's `purpose` / `notes` /
  `tags`) and `GET|PUT /box-metadata` (the box's own description, stored in
  `/etc/lager/box_metadata.json`) on the box HTTP server, plus
  `netMetadataSync` / `boxMetadataSync` in the `/status` capabilities block and
  the metadata itself on each entry of the `/status` `nets` array.

  The control plane has had the other half of this since May and gates its
  pushes on those two capability flags, so with nothing advertising them it
  skipped every push silently — no error, no log, no sign in the dashboard.
  A description typed into the dashboard was written to its own database and
  went no further, and `lager nets describe` on the box was invisible to it.
  Only `tags` moved at all, and only upward, because it is the one field name
  the two sides still had in common.

  The endpoint speaks today's vocabulary: `purpose` / `notes` / `tags`, the
  fields `lager nets describe` writes and the MCP server reads. It rejects the
  pre-0.24.0 `description` / `dut_connection` / `test_hints` names rather than
  storing keys nothing reads back. Metadata is merged, so a caller that knows
  only about prose cannot drop a `jlink_script` or a `safety_limits` ceiling
  the way a whole-record `PUT /nets/<name>` would; every record sharing a name
  is updated, because the MCP bench loader builds one descriptor per record and
  leaving a sibling behind would make which metadata an agent sees depend on
  file order.

  A field that `bench.json` overrides through `net_overrides` is reported back
  in `shadowed_by_override`. The bench loader applies those *after* reading
  `saved_nets.json`, so a write under one lands on disk and never reaches an
  agent; answering a bare success there would tell the caller a value synced
  when it did not.

- **`lager adc`, `dac`, `gpi` and `gpo` now work against a LabJack U3.** The
  box speaks to the T-series through LJM, which does not support the U3/U6 at
  all, so this is a second driver stack rather than an extension of the
  existing one: the Exodriver (`liblabjackusb`) plus LabJackPython's `u3`
  module, both added to the box image. The T7 path is untouched and the two
  can share a box -- they are distinguished by USB product id.

  A U3 pin is analog *or* digital depending on a whole-device bitmask, which
  has no T-series equivalent: `AIN5` and `FIO5` are the same physical line. The
  mode is therefore owned by the handle manager and set under its lock before
  every read or write, rather than by each driver -- a driver writing the mask
  itself would flip another net's pin and produce a plausible number instead of
  an error. On a U3-HV, `FIO0`-`FIO3` are fixed high-voltage analog inputs and
  are rejected for GPIO with an explicit message.

  Not yet supported on the U3: SPI and I2C, which on the T7 are driven through
  firmware registers that the U3 does not have. `lager instruments` advertises
  only the roles that have a driver behind them.

  Two differences from the T7 are deliberate and visible. The DAC range is
  0.04-4.95 V, not 0-5 V, and out-of-range values are refused rather than
  silently clamped by the hardware. And a U3 DAC has no readback at all, so
  reading one reports the value this process last wrote and errors if there
  is none -- reporting 0 V would be indistinguishable from a real measurement.

  Validated on a U3-HV (firmware 1.24) with DAC0 looped back to AIN0, DAC1 to
  AIN1 and FIO4 to FIO5: all 16 AIN channels, all 16 usable DIO, both DACs
  linear to within 20 mV across the full range, and the whole CLI path from
  `lager dac` through to `lager adc` reading the result back over the jumper.
  Two defects that only hardware could show were fixed in the process:

  - **The pin mux is written with `configIO`, not `configU3`.** They are
    different state -- `configU3` carries the power-up defaults, `configIO`
    the live mux -- and a mask written to `configU3` is accepted, reads back
    through `configU3` as though it worked, and leaves the pin in its old
    mode. Every flexible channel (`AIN4`-`AIN15`) failed with
    `PIN_CONFIGURED_FOR_DIGITAL`, and the memo then cached the ineffective
    write so the retry never happened.
  - **One device is one cache entry however it is named.** Entries are keyed
    by the serial the device reports, not the one the caller asked for. A U3
    reports no USB serial, so the scanner writes an empty serial slot and its
    nets resolve to "first found", while a record carrying the real serial
    names the same device a second way. Keying on the request made those two
    entries, and the second open then raced the claim the process already
    held and failed outright, in both orders, until `close_all`.
    A `None` request means "first found", which names one specific device
    rather than any device, so a box with two U3s still opens the free one
    instead of binding a serial-less net to whichever device another net
    happened to open.

  Both are covered by tests that fail if the fix is reverted. The `u3` test
  double now models `configU3` and `configIO` as separate state and raises
  `PIN_CONFIGURED_FOR_DIGITAL` for a flexible channel left digital -- without
  that split the whole suite passed with the mux bug in place.

  On a box carrying both families, note that LJM does not merely ignore a U3:
  asked for device type `"ANY"` it fails outright with
  `LJME_U3_NOT_SUPPORTED_BY_LJM` (1243) rather than skipping the device it
  does not support, so `ljm.openS("ANY", ...)` and `ljm.listAllS("ANY", ...)`
  stop working as soon as a U3 is plugged in. Every T7 path here names the
  device type explicitly and is unaffected; `read_adc(kind=...)` and the
  handle manager now say so where the default lives. The Exodriver build is
  pinned to `v2.7.0` rather than tracking upstream's default branch, which is
  currently ahead of its own newest tag.

### Changed

- **A second role on a dual-role instrument is now a notice, not a block.**
  Chips like the Keithley 2281S (battery or supply), the EA PSB pair (solar
  or supply) and the Rigol DP711 hid every remaining add row once any net
  was saved on them, treating a deliberate alternating-use setup — one
  battery net, one supply net, driven at different points in a test — as
  impossible. The drivers already make that setup safe: every write path
  re-asserts its own entry mode before touching the instrument, so driving
  one net simply ends whatever the other mode was doing.

  The TUI Add screen now shows the remaining role's row (unselected by
  default) with an informational notice explaining the mode switch, and
  `lager nets add` / `add-all` emit the same notice to stderr and proceed
  instead of refusing. Selecting both roles of a fresh chip in one batch is
  still rejected. The FT232H keeps its hard block: its MPSSE-vs-UART mode
  is fixed per open with no driver-side switching, so a second role there
  genuinely cannot work.

  Getting `add-all` there uncovered that it never reached these chips at
  all: its scanner-duplicate detector keyed offered channels per device
  only, so two roles legitimately sharing one physical channel (the 2281S
  offers channel "1" as battery AND as power-supply; the FT232H offers
  channel "0" per MPSSE role) read as "the box offered the same channel
  twice" and the whole instrument was silently skipped with a warning
  blaming the scanner. The detector now keys per device and role. With the
  chips reachable, a fresh dual-role chip offering several roles is refused
  with the same pick-one guidance mode-exclusive chips already got, rather
  than double-booked.

### Fixed

- **A box without a pigpio container now gets the default pigpio address
  instead of an empty one.** `start_box.sh` detected the address with

      PIGPIO_ADDR=$(docker inspect ... pigpio 2>/dev/null | tr -d '\n' || echo "172.18.0.2")

  where `||` tests the pipeline, and the pipeline ends in `tr`, which exits 0
  whether or not `docker inspect` produced anything. The fallback was therefore
  unreachable, and the container was started with `--env PIGPIO_ADDR=` (empty).
  The Python side does not recover it either: `os.environ.get('PIGPIO_ADDR',
  '172.18.0.2')` returns the empty string for a variable that is set and empty,
  so a default was applied at neither end. Measured on a box with no pigpio
  container: the value reaching the container was empty.

  The result is now validated as an address rather than merely non-failing,
  which also covers the second way the detection returns a non-address -- a
  pigpio container that exists but is not attached to `lagernet`, where the
  template renders the literal `<no value>`.

- **A UART net is no longer held indefinitely after its interactive client
  goes away.** `lager uart <net> -i` could leave the net stuck reporting
  "already in use by another session" on every subsequent invocation, with no
  cure short of restarting the box's container.

  The box reclaims a UART session by asking whether its read loop is still
  making progress, via a `last_activity` heartbeat. But that heartbeat is
  written *by the read loop itself*, so it proves the loop is iterating — never
  that anyone is still listening. A client that goes away leaves a perfectly
  healthy loop refreshing it forever: emits into an empty Socket.IO room are a
  silent no-op, so the session kept its per-net/per-device guard and its
  exclusive `flock` on the tty, and the 30s staleness bound was unreachable by
  construction. The 0.31.14 reclaim addressed a *wedged* reader and could not
  see this case.

  The specific way this became permanent: `start_uart` and `disconnect` are
  dispatched on different threads, so a client that opens a session and closes
  it again straight away can have its disconnect handler run first, find
  nothing registered, and return. `start_uart` then registers a session with no
  client and no cleanup path left. Reproduced on real hardware: still held 246s
  later with no
  sign of clearing, and the box log shows the disconnect landing 100ms before
  the registration it was supposed to clean up.

  The read loop now also asks the connection manager directly whether its
  client is still on the `/uart` namespace, and exits on the first iteration
  where it is not. Measured on the same box, the same race now releases the
  net in ~2ms. The check is fail-open: a socketio whose manager cannot be
  introspected reports "still there", so an unknown answer can never tear down
  a live session, and it is deliberately not consulted during a device
  re-enumeration, where a session is expected to sit and heal. This is the same
  fix RTT received in 0.36.0; the two now match.

  It does **not** shorten the case of a client that stops answering without
  closing its socket (host suspended, VPN dropped). The connection manager
  still reports that sid connected until engine.io's ping timeout, so the net
  stays reserved for ~85s regardless — measured 92s before, 89s after. Use
  `lager uart <net> --force` for that. (The equivalent RTT note in 0.36.0 says
  this check collapses the 85s window. It does not; that description is being
  corrected here rather than repeated.)

  Two CLI-side contributors to the same stranding are fixed with it. `stop_uart`
  was sent only on the normal exit path, so Ctrl+C skipped it and left the
  release to the socket.io disconnect alone — and teardown restored the terminal
  *before* disconnecting, so the user saw what looked like a returned prompt
  while the disconnect was still pending and would reasonably Ctrl+C the "hung"
  process, killing it. Teardown now runs on every exit path, socket first, and
  survives a second Ctrl+C. It also sends `stop_uart` whenever `start_uart` went
  out rather than only when the session came up, so a session the box registers
  just after the client stops waiting is not orphaned from birth; that wait grew
  from 5s to 15s, since the box will sit through a re-enumeration for up to 60s.

- **Editing a net's details in the Net-Manager TUI no longer discards the rest
  of the record.** The Edit Details dialog built a fresh record from the five
  fields it displayed plus the three it edits and sent that to
  `PUT /nets/<name>`, which replaces a net wholesale — so writing a description
  silently dropped `jlink_script`, `openocd_config`, `safety_limits`,
  `usb_identity`, `params`, `device_path` and `channel_key`. A debug net lost
  its script and a supply lost its ceiling, at the moment somebody documented
  it. The dialog now fetches the stored record and mutates it in place, which
  is what `lager nets describe` has always done.

- **`DebugNet.flash()` / `.erase()` now take the DA1469x QSPI flash-loader
  path on OpenOCD, matching the CLI.** On a DA1469x target behind an OpenOCD
  probe, `lager debug <net> flash` worked but the same operation through the
  Python Net API (`Net.get(..., NetType.Debug).flash(bin, 0x16000000)`) died
  with a bare `** Programming Failed **`, and `.erase()` silently never touched
  the external QSPI NOR. The DA1469x special case — mainline OpenOCD has no
  QSPI flash driver for the family, so the RAM-resident Apache Mynewt
  flash_loader must be driven instead of `program`/`flash_erase_all` — existed
  only in the HTTP service path (`service.py`), not in `debug_net.py`. Both
  methods now dispatch through the same `da1469x_loader` helpers with the same
  family predicate, so callers keep passing absolute XIP addresses exactly as
  on the J-Link path. Loader failures now raise a message naming the loader
  step that failed instead of a raw OpenOCD tcl traceback, and a flash that
  dies after its erase says the board may be left blank. Non-DA1469x OpenOCD
  targets and the J-Link backend are unchanged.

- **Lateness alone filed a new `bench-alert` issue every night.**
  `bench_schedule_check.py` appended its lateness finding to the same
  `problems` list as the gap and stale checks, and any non-empty `problems`
  exits 1 and fires `bench_alert.sh`. That script searches only for an **open**
  issue carrying the label, so the recovery job closing one on a green night
  guaranteed the next watchdog run created another rather than reopening it.
  With the mean delay sitting around 4.1h against a 3h threshold since a regime
  change on 2026-08-27, the steady state was one new issue per day for a
  condition that will still be true tomorrow -- and a `bench-alert` issue that
  is usually open for the boring reason is one nobody reads on the night it is
  open for a real one.

  The delay is GitHub's scheduled-event queue. Nothing in this repository can
  bound it, and `nightly-bench.yml` already says so. Lateness is therefore
  reported rather than alerted: `check_lateness()` returns warnings instead of
  problems, the tool writes `warnings.txt` and still exits 0, and the watchdog
  puts the trend in the run summary on every run while folding it into the
  alert body whenever something else fires -- which is when a reader needs it,
  because "the night is 5h late" is what makes a missed night ambiguous.

  Raising the threshold was the alternative and is worse: it silences the
  signal on exactly the nights it was built to catch, and re-mutes itself as
  the queue degrades further. The measurement is kept; only the paging is
  dropped. `TestLatenessIsReportOnly` fails if lateness reaches the problems
  list again.

- **The `authorized_keys` probe withdrew the operator's own SSH identities, so
  it could not answer for the boxes it exists to repair.**
  `key_installed_on_box` asks a box directly whether `lager_box` is in its
  `authorized_keys`, and offered that key with a lone `-i` so the query could
  authenticate at all. But `-i` replaces ssh's built-in identity list rather
  than adding to it -- the same defect fixed for `lager ssh` in v0.45.1 -- so
  naming `lager_box` withdrew `id_rsa`, `id_ed25519` and the rest. On a box
  authorized with one of those and not yet with `lager_box`, ssh had nothing
  usable to offer and the probe returned `None`, meaning "could not ask".

  Both callers read `None` as "do not fail". `lager update` prints `SSH key
  installed successfully! Future connections will not require a password.` on
  it, and `lager ssh-setup`'s post-install verification skips its error. So
  the check written to catch a silent no-op was itself silently skipped, on
  exactly the boxes being repaired.

  The probe now offers `lager_box` first and then each of ssh's default
  identity files that exists, through a `widened_identity_args()` helper that
  `lager ssh` shares -- one definition, so the two cannot disagree about what
  `-i` does. `probe_box_identity` is deliberately unchanged: it sets
  `IdentitiesOnly` on its keyed attempt because it has to isolate whether that
  particular key is the one being accepted.

- **`setup_battery(soc=0)` set nothing and said nothing.** The Keithley battery
  mapper guarded `soc` with `!= None` and then again with a bare truthiness
  test. `0` is falsy, so a state of charge of 0 fell through both the range
  check and `set_soc`: no exception, no log line, no return value, and the
  simulation kept whatever charge it already had.

  0 is the interesting end of the range for a discharge test, and it sits
  inside the range the neighbouring error message advertises -- so the message
  said 0 was acceptable while the code discarded it. Every other parameter on
  `setup_battery` (`voltage_full`, `voltage_empty`, `current_limit`, `voc`,
  `capacity`, `sim_mode`, `model`) is guarded by `!= None` alone, which is why
  the extra test read as belt-and-braces rather than as a behaviour change. The
  driver underneath always handled 0 correctly; only the mapper dropped it.

  This is a behaviour change, not a cleanup: `set_soc(0)` is now called where it
  previously was not.

- **The supply suite's bench-fixture note printed on passing assertions.** The
  unloaded-current checks in `test_supply_Rigol_DP821.py` annotate a failure
  with the fixture wired to the channel under test, so a red night does not
  cost the next reader a re-derivation of which channel goes where. `_record`
  takes one detail string and prints it on both outcomes, so the note went out
  on passes too -- three lines per CH2 run, on every nightly, explaining a
  fixture that was not causing anything.

  The note is now built only for the failing branch. Both call sites already
  compute the verdict on the line above, so this is a condition at the call
  rather than a change to what the note says. The note itself is kept: the wire
  cost three rounds of triage before anyone wrote it down, and the assertion
  that trips on it needs to name it.

- **`lager usb <net> cycle` reported "no device on this port" on ports that had
  one.** The message is box-side and the CLI echoes it verbatim. `USBNet.cycle`
  ended `return None` unconditionally and only the Plugable driver overrode it,
  so on an Acroname or YKUSH hub the box answered `None` for every cycle
  whatever was plugged in -- not an edge case on those drivers, but the only
  behaviour they had. Cycling four ports on a bench printed it every time while
  the devices behind them demonstrably re-enumerated, taking new USB device
  numbers across the window.

  It reads as an authoritative statement that the hub sees nothing attached,
  and it was taken that way during a hardware fault: it produced a written
  conclusion that an instrument "is not even asserting its USB data-line
  pullup", which nothing supported. During a fault a false "no device here" is
  close to the most expensive thing a tool can say, because it points the
  investigation at the device rather than at the tool.

  `cycle` now answers from the kernel's own USB topology, so every driver gets
  a real verdict without implementing one. The bus is sampled before the port
  is cut and again while it is dark: whatever left the bus in between is what
  that port carries, which is the only moment the question has an unambiguous
  answer. A device that returns reports `device re-enumerated`; one that does
  not reports the timeout; and "no device on this port" is now claimed only
  when the bus was actually readable -- a box that cannot read its own topology
  says so instead.

  Two consequences. A successful `cycle` now takes as long as the device needs
  to come back, up to 5s on top of the off-time, where it used to return
  immediately. And the MCP `power_cycle_hub` tool no longer pays a blind
  4-second sleep on every call: it waits only when nothing can be observed.

- **`lager logic <net> trigger spi` failed on a call to a method that did not
  exist.** The mapper's `set_trigger_data` reads the configured data width when
  the caller does not pass one, and the name it called -- `get_trigger_spi_width`
  -- was defined nowhere. The mapper's `__getattr__` forwarded it to the Device
  proxy, where it resolved locally and then 404'd on the box as
  `Function not found: get_trigger_spi_width`. It was the last remaining
  failure in the logic suite.

  The whole SPI trigger surface behind it was missing the same way, so the
  driver gains all of it: the three sources, the three trigger levels, the
  clock slope, the framing condition and its chip-select idle level, the
  framing timeout, the data width and the data value, plus the acquisition
  trigger status the settings object reports. Nineteen methods, each removed
  from `test/unit/box/mapper_undefined_baseline.txt` in the same change --
  that guard is two-sided and fails if an implemented name is left behind.

  **Every query was confirmed against the instrument rather than against the
  programming guide.** That distinction is load-bearing: a node can be
  accepted, report `0,"No error"`, and still never answer, in which case the
  read times out and no respelling helps. Four plausible spellings behave
  exactly that way on an MSO5074 and are deliberately not used. The three
  level nodes were told apart by writing distinct values and reading them
  back, rather than inferred from their names.

  The logic suite gains four checks driving the new nodes. `trigger spi` with
  no arguments passed while ten of these were undefined, which is how the gap
  stayed invisible until a hardware run hit it.

- **A LabJack that is not a T7 no longer lands on the T7's code paths.** Three
  places asked "is this net a LabJack?" with a substring test and then assumed
  LJM. Each failed quietly rather than loudly: a DAC net would be handed the T7
  driver and, on a box with both models, write `DAC0` on the wrong instrument
  and report success; `/nets/state` would batch-read it through LJM register
  names; and the shared device lock collapsed both models onto one key for any
  net saved without an address, which LabJack nets routinely are. The T7, a
  bare `t7`, and an empty instrument keep exactly the behaviour and the lock
  identity they had.

## [0.45.1] - 2026-09-02

### Changed

- **`secure_box_firewall.sh` no longer claims an outcome it cannot deliver.**
  The script ended a successful run with `[OK] External access blocked for
  Lager services`, and `SECURITY.md` says the opposite: UFW governs traffic to
  the host, and it does not filter the ports the box's containers publish,
  because Docker installs its forwarding rules ahead of the host chain. Both
  statements described the same deployment and the script's was the wrong one.
  An operator reads that line last, so it is the impression they keep, and the
  policy correcting it lives in a file they have no reason to open at that
  moment.

  The script now reports what it configured rather than what it achieved --
  `[OK] Host firewall configured for Lager services` -- and closes with a note
  stating the limit and pointing at the Security Model section of
  `SECURITY.md`. The same overstatement is corrected in the script's own
  Security Model header, in the progress line that announced it was "blocking"
  Lager services from external networks, and in the deployment reference.

  No rule the script writes changes. Whether a rule then governs a
  container-published port is a separate question, tracked separately.

### Fixed

- **`lager ssh` refused boxes that a plain `ssh` reached.** When
  `~/.ssh/lager_box` exists, `lager ssh` passes it with `-i` so a box that
  authorizes only that key connects without a password. But `-i` does not add
  to ssh's identity list; it replaces it. ssh's own defaults -- `id_rsa`,
  `id_ecdsa`, `id_ed25519` and their `-sk` variants -- were no longer offered,
  so a box authorized with one of them and not with `lager_box` answered
  `Permission denied (publickey)` even though `ssh user@box` worked. A stale
  or never-installed `lager_box` key thus locked `lager ssh` out of every box
  the user had set up with `ssh-copy-id`, and the only cure was deleting the
  key.

  `lager ssh` now offers `lager_box` first and then each of ssh's default
  identity files that exists on the machine, in the order ssh would have tried
  them, so both kinds of box connect. Nothing else about the session changes:
  `~/.ssh/config` identities and agent keys remain on offer, and with no
  `lager_box` key present the command still passes no `-i` at all. The
  non-interactive commands (`install`, `uninstall`, `box-config`) already
  probed with the key and retried without it, and are unchanged.
  `test/unit/cli/test_box_ssh_identity.py` pins the order.

- **The instrument scan wrote G-code into serial ports it did not own,
  including live DUT consoles.** A `lager uart` session would periodically
  receive the literal text `M105`, which the DUT echoed and answered with
  `Error: Unknown command: M105`. `M105` is the handshake the box uses to find
  a Dexarm robot arm: `_by_handshake` globbed every `/dev/ttyUSB*` and
  `/dev/ttyACM*` and wrote to each one not in an exclusion set. It opened
  without `exclusive=`, so pyserial skipped its flock branch entirely and
  opened straight through the lock a live session was holding -- flock is
  advisory and only arbitrates between processes that both take it.

  The exclusion set had three holes of its own. It was an allowlist of
  *recognized* hardware, built from `scan_usb`, which only emits entries for
  VID:PIDs in `SUPPORTED_USB` -- so a CH340, an FT230X, a vendor CDC bridge or
  any other unlisted USB-serial chip was invisible to it and got written to.
  It read `tty_path`, the primary interface only, leaving channels B/C/D of an
  FT2232H/FT4232H unprotected while channel A was excluded. And it never
  consulted saved nets at all, so a net's own console port was not excluded
  unless the scan happened to recognize its adapter.

  The handshake is now gated on the Dexarm's `0483:5740` -- a pair the code
  already hardcoded when synthesizing the arm's address, but never used to
  decide whom to write to -- resolved through the existing sysfs cable
  enumeration and failing closed, so a tty whose identity cannot be
  established is not written to. The exclusion set gains every tty of every
  multi-interface chip and every tty owned by a saved `uart` net, including
  legacy nets pinned to a bare `/dev/tty*` that carry no durable USB identity.
  Ports are opened with `exclusive=True` and skipped when held. What keeps the
  probe away from a board wired for DTR/RTS auto-reset is that gate rather than
  the line state: in the default mode a port that is not already a Dexarm is
  never opened at all, which is strictly stronger than opening it with a line
  held low. DTR is asserted, because a CDC-ACM device gates its transmitter on
  it and the arm is silent without it; RTS is not needed and stays low.
  `LAGER_ARM_PROBE` sets `auto` (default), `off`, or `force`; `force` widens the
  VID:PID gate only and keeps every other guard.

  The exclusion set is durable, not a function of who happens to be connected:
  a saved uart net's ttys are excluded whether or not a session is open on them,
  so the port a DUT console lives on is protected while it sits idle as well as
  while it is in use. The exclusive open is a second layer under that, not the
  thing carrying it -- which matters because the failure being fixed here is a
  scan that ran between sessions as readily as during one.

  Bench-validated on a four-channel FTDI (`0403:6011`) whose uart net sits on
  interface 2, alongside an unrelated CDC device absent from `SUPPORTED_USB`:
  six stray `M105` arrived in a live session across five scans before, none
  across ten after, with every one of the adapter's four ttys reported as owned
  and the unrecognized CDC device refused by the identity gate. The instrument
  list was unchanged. Separately validated against a real arm: it is still
  detected, and `lager arm <net> position` still answers over a saved arm net.

- **An attached Dexarm was not detected at all, for two further reasons.** Found
  while validating the above against real hardware. The arm answered the
  handshake and was then discarded, because `_get_serial_by_port` resolves the
  USB serial with `udevadm info`, which reads the udev runtime database -- a
  container without `/run/udev` mounted has none, so udevadm returns the
  device's `P:`/`M:` lines and no `E:` properties at all, and every
  `ID_SERIAL*` key the code looks for is simply absent. It now falls back to
  the serial sysfs already carries, which the cable enumeration has read
  anyway. Separately, the probe slept a fixed 10ms and then did a
  non-blocking `read_all()`; the arm replies in more than that, so the read
  raced hardware that was about to answer. It now blocks on `read_until`,
  bounded by the port's existing one-second timeout.

  Two supporting fixes. The probe's `@with_timeout(seconds=10)` is
  SIGALRM-based and a documented no-op off the main thread, so under the
  threaded HTTP server -- the path that actually serves `/instruments/list` --
  it had no overall cap at all; the loop now enforces the same budget
  directly. And both `/instruments/list` handlers now log the requester: the
  scan is never cached, so every request is a full re-probe, and this is the
  only record of which caller caused a given write.

  `test/unit/box/test_usb_scanner_custom.py` pins all of it, including that a
  real Dexarm is still detected -- the gate must not filter out the hardware
  it exists to find.

- **The bench watchdog alarmed on a late night as though it were a missed
  one.** `bench-watchdog.yml` carried its own copy of the thresholds
  `tools/bench_schedule_check.py` reads, and the two drifted when the tool was
  rewritten from interval-based to lateness-based checking. Two defects fell
  out. `SCHEDULE_GAP_ALERT_HOURS` was set to 26, overriding the tool's 36 -- the
  gap check exists to catch a night that certainly did not run, which is why its
  threshold sits well above the 24h nominal, and at 26h it fired on a 26.7h
  night that had merely started late. `SCHEDULE_DRIFT_WARN_HOURS` was still set
  and read by nothing, the check it configured having been replaced by one
  reading `SCHEDULE_LATENESS_WARN_HOURS`; two further names the tool reads were
  never set and ran on defaults.

  Every threshold now lives in the tool alone, where each is documented with its
  reasoning, and `test/unit/test_bench_watchdog_env.py` fails if one reappears
  in the workflow. Nothing could catch this before: the tool's tests pass
  thresholds explicitly and never read the workflow, and neither `zizmor` nor
  `actionlint` checks that an `env:` name is one the consuming script reads.

- **Seven range checks in the instrument mappers rejected nothing.** Each was
  written with its bounds inverted -- `if 4 > bits > 32:` -- which Python
  chains into `4 > bits and bits > 32`. No number satisfies both, so the
  branch was dead and the `raise` under it unreachable, while the message
  promised a range. An out-of-range width passed validation and reached the
  instrument; what happens there is not established, because the write may be
  clamped, rejected silently, or accepted into a state the caller did not ask
  for.

  Corrected to `not (LO <= x <= HI)`, the form `rigol_mso5000.py`'s
  cursor-position checks already use, at: the UART trigger data width, the I2C
  trigger address width and data byte width, the SPI trigger data width, the
  UART and SPI bus data widths, and the Keithley battery state-of-charge.
  Three of the messages said only "is not a valid value" and now name the
  range, as their siblings already did.

  `test/unit/box/test_mapper_range_checks.py` pins both halves: every site
  rejects at each end and still accepts a valid value, and a tree-wide scan
  fails on this shape anywhere in `box/` or `cli/` -- including in a
  validation nobody has written yet.

- **`tools/check_coverage_counts.py` reported a failing test suite when the
  real problem was a missing pytest plugin.** The checker runs each suite with
  `--timeout=60`, which needs `pytest-timeout`, and nothing a contributor can
  install declares it -- `test/requirements-unit.txt` names neither pytest nor
  the plugin, and CI installs the pin inline. On an environment built from the
  repo's own files every suite therefore died at argument parsing, and the
  checker printed `suite FAILED:` followed by a suite name. That suite passes
  when run by hand. Four fresh environments hit it in one day, each costing a
  few minutes to work out that the tests were never the problem.

  pytest rejects an unrecognized argument before collecting anything, exits 4,
  and writes the reason to stderr -- which the checker captured and discarded,
  so the misleading headline had an empty stdout tail underneath it. The
  checker now recognizes that case and names the plugin and the install
  command instead, and both of its failure paths print stderr as well as
  stdout, so a failure explained only there still reaches the reader.

## [0.45.0] - 2026-09-01

### Changed

- **`SECURITY.md` gains a Threat Model, and stops recommending the host
  firewall as the boundary.** The policy told operators to verify UFW as the
  control restricting access to a box. UFW governs the host, but it does not
  filter the ports the box's containers publish -- Docker installs its
  forwarding rules ahead of the host chain -- so a published service port is
  reachable from anywhere that can route to the box whatever `ufw status`
  reports. The guidance now says to treat network reachability as the boundary
  and put the box on a VPN or isolated LAN.

  The new Threat Model section records what is deliberate rather than
  overlooked: that `POST /python` and the breakpoint console run user code
  because that is the product, that box error strings are the diagnostic
  surface and are not genericised, that paths built from client-supplied names
  are contained at each join, and that a path *received* as a parameter is
  checked on entry even though static analysis cannot credit it. It exists so
  an accepted finding has a written reason rather than a bare dismissal.

- **Whether the bench has a Keithley 2281S is now a repository variable.** Its
  USB device port stopped presenting on 2026-08-31: the instrument powers up and
  boots, and its AC relay switches audibly, but it never reaches the USB bus. That
  is not the bench -- two hub ports across two segments were tried, the cable was
  swapped, and the same hub cold-booted three other devices on demand during the
  same session.

  While it was listed unconditionally, every nightly failed at instrument power-on
  and skipped every suite, including those for the Rigol DP821, which is healthy.
  `KEITHLEY_PRESENT` now gates its entry in the expected inventory in all three
  bench workflows, and every suite that drives the instrument, so one variable
  restores it the day it comes back rather than several edits in several places
  that can drift apart. It is currently unset, which is what a bench without that
  instrument should say.

- **The undefined-method guard now covers the whole MSO5000 mapper, not just
  its logic surface.** The previous version walked `net.py`'s Logic branches and
  filtered mapper calls to names containing `la`, which is why it did not see
  `get_trigger_spi_width` -- called by the analog mapper, and found only when a
  hardware run hit `Function not found: get_trigger_spi_width`.

  Widened to every mapper class, the walk finds **115** names that no driver
  defines, across the trigger-settings and bus-decode surfaces. Each is a
  command that fails at runtime and cannot fail earlier, because the mapper's
  `__getattr__` forwards any name to the box and the only real check there is a
  bare `hasattr`.

  They are recorded in `test/unit/box/mapper_undefined_baseline.txt` so the
  widened guard can land without turning a required context red. The check is
  two-sided: a new undefined name fails it, and so does a baselined name that
  has since been implemented but not removed, so the list ratchets down and
  cannot rot. Both directions are exercised by the suite.

- **The supply suite now captures evidence when its unloaded-current check
  fails, instead of only reporting the number that failed.** That check has gone
  red twice on a channel which measures a clean `0.0000 A` whenever anyone looks,
  and the previous attempt at a fix -- waiting for the output to reach regulation
  rather than sleeping a fixed interval -- did not hold. It failed again
  afterwards at both assertion sites.

  A hand-run probe did not reproduce it either: five cold enables on that
  channel, 189 samples, every one exactly `0.0 A`, with the regulation wait
  returning `0.0` each time. That is worth recording on its own, because it is
  much stronger support for "the channel draws nothing in steady state" than the
  sweep the bench README cites. **Raising the threshold for this channel would
  therefore hide a real anomaly rather than accommodate a known load.**

  So this change deliberately does not adjust the assertion, the threshold or
  the settle. The cause is not known, one fix has already been shipped against a
  cause that turned out to be wrong, and the event is too rare to chase by hand
  at roughly one failure in three runs. Instead, a failure now prints:

  - ten consecutive `current()` reads with timestamps. Each is a fresh
    `:MEAS:CURR?`, so a run of byte-identical values is a register that is not
    being reacquired.
  - `voltage()`, `power()` and `state()`.
  - one `measure()` call, which is a single `:MEAS:ALL?` acquisition. If that
    triple disagrees with the `current()` reads beside it, the two paths are
    seeing different samples.

  That distinction is the open question. The failing runs report a
  self-consistent `5.0 V / 0.24 A / 1.2 W` triple across four reads inside 22 ms,
  and `0.0000` three seconds later, which a live measurement does not easily
  explain and a stale one does.

  The capture is best-effort throughout: every read is guarded and nothing in it
  raises, because a diagnostic that can fail the suite it is diagnosing is worse
  than no diagnostic. Both a latched-reading stub and a stub whose every call
  raises are exercised against it.

### Fixed

- **The supply suite read an unloaded channel while it was still discharging,
  and called the transient a steady load.** The nightly's Rigol DP821 CH2 check
  had been failing intermittently since 2026-08-14 with readings of 0.11 A,
  0.18 A and 0.24 A against a 0.1 A limit, on a channel that measures a clean
  0.0000 A once settled -- 96 samples across four setpoints, no spread.

  The settle helper waited for the output to reach its setpoint and then for
  the current readback to stop moving, and it treated two consecutive reads
  agreeing to within 5 mA as stopped. The failure-time capture added last
  release fired for the first time and showed why that is a different claim:
  the reading held 0.17 A across two reads 60 ms apart and was 0.0 by 130 ms,
  so the pair agreed with each other while the output was still discharging
  into the ADC input wired to that channel. `power()` already read 0.0 and the
  atomic `measure()` reported 0.00 at the same moment, so the two readback
  paths disagreed by an entire transient. A pause is not a settle.

  The reading must now hold across four consecutive samples, a window longer
  than any plateau measured on this bench, and a reading that pauses and then
  moves restarts the count. The threshold is unchanged: at 0.1 A the assertion
  was always right, and raising it would have hidden a real anomaly rather than
  accommodated a known load. A genuine steady draw reads the same value at
  every sample, settles at once, and still fails the assertion -- which the
  helper must never decide for its caller, and which is now pinned by tests
  that replay the captured transient.

  The current-limit readback check got the same treatment; it had a flat 0.2 s
  sleep against a readback its own assertion reads. And if the check ever trips
  again on a channel declared as wired, the failure now names the fixture
  instead of leaving the next reader to re-derive it.

- **Both bench fixes above reached one of the three workflows that needed them,
  and the nightly stayed red.** The nightly runs Box Lifecycle first and the
  instrument sweep second, as separate workflows. The Keithley gate and the relay
  retry were applied to the sweep only, so the lifecycle job still waited for an
  instrument that is off the bench, still failed at power-on after 180 seconds,
  and still skipped the sweep that carried the fix. A run dispatched against the
  very commit that added the gate failed with `Did not enumerate within 180s of
  relay power-on: Keithley_2281S`. The weekly extended bench had the same two
  gaps and would have failed the same way on its next Saturday.

  All three workflows now run a byte-identical power-on block. That was already
  the stated intent -- one of them carried a comment asking the next reader to
  keep the copies in sync -- but nothing checked it, which is precisely how a fix
  came to be written, reviewed, merged and still absent from the job that runs
  first. `test/unit/box/test_bench_power_on_blocks_match.py` now compares the
  three and fails `unit (box)` on any drift, and separately refuses to let any of
  them name the Keithley unconditionally.

- **The bench watchdog reported green while the nightly schedule decayed, and
  again on a night that did not run.** It asked one question -- is the newest
  scheduled run more than 26h old? -- sampled whenever its own six-hourly cron
  happened to fire. Nominal spacing is 24h, so that left two hours of headroom
  checked at four arbitrary offsets a day, and GitHub's scheduled-event queue
  spends it.

  Spacing turns out to be the wrong measure. Across the ten scheduled runs to
  2026-09-01 the intervals ranged 17.9h to 33.6h and averaged 24.47h against a
  nominal 24h -- almost no signal -- because a night that starts late shortens
  the next interval and the average repairs itself. Measured against the cron
  instead, the same ten runs read 0.4h, 0.5h, 0.6h and 0.6h late, and then
  4.6h, 4.8h, 4.6h, 7.3h, 10.2h and 10.9h. The schedule turned on 2026-08-27
  and nobody saw it for four days.

  The watchdog now checks three things that mean different things: an interval
  large enough that a night was certainly skipped, nothing scheduled arriving
  at all, and the mean delay against the cron -- which is the leading indicator,
  because once a night is hours late, late and missed stop being
  distinguishable until it either arrives or does not. The cron is read from
  `nightly-bench.yml` rather than copied, so the two cannot drift.

  The arithmetic moved to `tools/bench_schedule_check.py` with
  `test/unit/test_bench_schedule_check.py` behind it. It was wrong for as long
  as it was inline YAML with nothing able to test it, and one of the new tests
  pins the specific blindness: a schedule that slips a fixed amount and then
  holds is spaced at exactly 24h while every run is hours late.

  `nightly-bench.yml`'s own comment also implied the queue delay was bounded at
  the 78 minutes once observed. It is not, and it now says so.

- **A hardware-service self-restart could fail the whole nightly at its first
  command.** The service exits by design when it finds an orphaned USB claim, so
  the supervisor can respawn it with a clean USB context, and it is unavailable
  for about four seconds while that happens. The two relay writes that open the
  bench run were bare under `set -e`, so the night's first hardware command was a
  coin flip against that window -- run 33318035290 lost it, lifecycle failed,
  integration was skipped, and the night produced no instrument coverage at all.
  The enumeration loop directly below those calls already tolerated transients for
  the same reason; now the writes do too, in all three bench workflows. The relay
  level latches in LabJack hardware, so a retry is idempotent.

- **The Architecture page said three things about the box that are not true, and
  a user hitting `[Errno 16] Resource busy` had nothing to read.** Drawing the
  box-internals diagram in Mermaid last time forced explicit arrows, and the
  arrows asserted a topology nobody had checked against the source. Checking it
  now:

  - **`NetsCache` is per-process, not per-box.** It is a singleton keyed on a
    class attribute and a `threading.Lock`, so the guarantee is one per
    interpreter. The box API, the hardware service, the debug and MCP services,
    and every `lager python` subprocess each hold their own copy of
    `saved_nets.json`. The diagram drew one, inside `:8080`. Each copy
    invalidates on mtime, so they converge on their own -- but each pays its own
    first read, two can briefly disagree, and a restarted service comes back
    cold. That is now a note rather than more boxes in an already busy diagram.
  - **Dispatchers do not run in the hardware service.** `:8080` imports no
    dispatcher; it resolves a driver module by name, instantiates it, and calls
    the method. Net resolution happens in the *caller's* process -- the box API's
    handlers, or the user script -- which is also where its `NetsCache` copy
    lives. The diagram put dispatchers behind `:8080`, and the CLI sequence
    diagram had the box API posting to the hardware service before the net was
    resolved, which is backwards.
  - **A user script does not drive every instrument in-process.** Supplies,
    scopes, battery simulators, e-loads and solar simulators are all reached
    through the same `/invoke` proxy the box API uses, so the hardware service
    keeps sole ownership of the VISA session. Only the direct-USB drivers
    (LabJack, USB-202, FT232H, Aardvark, Joulescope, PPK2) are constructed in the
    subprocess, and the execution service releases the hardware service's claims
    on those before spawning -- while deliberately leaving the VISA sessions
    open, because tearing them down is what produced `[Errno 16] Resource busy`
    in the first place.

  The last correction supersedes a claim from the previous pass: the calls
  between services are `9000 -> 8080` **and** `subprocess -> 8080`, not `9000 ->
  8080` alone.

  Troubleshooting gains an entry for `[Errno 16] Resource busy`. The string
  appeared nowhere in the published docs except release notes, so the one failure
  the box's own source comments call out by name had no page a reader could land
  on. It says which paths cannot produce it, which can, and points at
  `lager diagnose`, whose VISA section already reports a held shared session
  correctly.

- **`lager logic <net> disable` asked the scope a question it never answers.**
  `Net.disable` polls all sixteen digital channels through
  `is_la_channel_enabled`, which queried `:LA:DIGital<n>:DISPlay?`. That is the
  symmetrical-looking partner of the write the enable path uses, and on an
  MSO5204 it is not answerable: the read blocks for the full VISA timeout and
  `:SYSTem:ERRor?` afterwards reports `0,"No error"`, so the instrument accepted
  the header and produced no response. Sixteen channels meant sixteen timeouts
  before the command failed.

  Measured on hardware, the rest of the subtree behaves the same way --
  `:LA:DIGital0:POSition?` also hangs -- while `:LA:STATe?`, `:LA:ACTive?`,
  `:LA:SIZE?` and `:LA:POD<n>:THReshold?` all answer in about 20 ms. Treat
  `:LA:DIGital<n>:` as write-only.

  The state is readable, just not there: `:LA:DISPlay? D<n>` returns it in 20 ms,
  and that is what the method asks now. The automatic "switch the analyzer off
  once the last channel goes" behaviour is kept rather than dropped, and the
  sixteen-query loop costs about a third of a second.

- **`lager logic <net> enable` and `disable` called ten driver methods that
  were not defined anywhere, so they failed on every instrument.** The issue
  found three. Walking the call sites found seven on `Net.enable` / `Net.disable`
  (`is_la_enabled`, `enable_la`, `enable_la_channel`, `set_la_active_channel`,
  `disable_la_channel`, `is_la_channel_enabled`, `disable_la`) and three more
  the logic mapper calls (`set_la_threshold`, `set_la_display_position`,
  `set_enabled_channel_size`). The MSO5000 driver defined eighty methods and
  none of them was logic-analyzer related.

  All ten are implemented, plus three read-backs, against `:LA:STATe`,
  `:LA:DIGital<n>:DISPlay`, `:LA:ACTive`, `:LA:POD<n>:THReshold` and `:LA:SIZE`.
  A digital channel index is range-checked to D0-D15, and deliberately does not
  use the `channel or self.channel` idiom the analog methods use: D0 is valid and
  falsy, so `or` would silently redirect a request for D0 to the net's channel.

  **Nothing local could have caught this, which is the more interesting half.**
  A net's device sits behind two chained catch-all `__getattr__` methods, so
  every attribute appears to exist on the caller's side and the call still fails
  on the box, where the check is a bare `hasattr` on the driver. `hasattr` guards
  written against that device therefore cannot be False. The new tests do not
  mock the device: they read `net.py`'s Logic branches and parse the mapper to
  recover the names actually called, then assert each one resolves on the driver.
  A guard test asserts the walkers matched something, so they cannot pass by
  finding nothing.

- **`LogicDisplaySize.Medium` set the display to large, and `Large` set it to
  medium.** The two enum members had their command strings crossed. The second
  element of each pair is the abbreviated form the instrument echoes, so reads
  were wrong in the same direction as writes.

- **`lager logic` reported success after a box-side failure.** The worker
  functions returned nothing, so an error from the box printed a traceback and
  the command still exited 0. They now report the failure on stderr and exit
  non-zero. Two related holes closed with it: an unknown net name fell through to
  success without printing anything, and four `hasattr` guards that can never be
  False read as safety checks while doing nothing.

  **Not yet validated on hardware.** Every SCPI string here is written from the
  programming guide and has not been sent to an instrument. The unit tests pin
  what each method emits, not what the instrument does with it.

- **`POST /debug/connect` now validates the port overrides it accepts, and
  answers `400` rather than `500` for a malformed request.** `gdb_port`,
  `swo_port`, `telnet_port` and `rtt_telnet_port` were forwarded from the
  request body exactly as they arrived, and they are used to build the debug
  backend's command line. Each is now coerced with `int()` and range-checked to
  1-65535 at the boundary, and a request carrying anything else is refused with
  a message naming the field. An absent key still means "no override" and takes
  the slot allocator's value; a numeric string still works. An explicit `null`
  is now named at the boundary instead of failing later inside port arithmetic,
  and `true`/`false` no longer coerce to port 1. The status code matters
  because the CLI keys its "update the box" hint on the shape of a failure, so
  a bad request must not look like a broken box.

- **A probe serial the debug backend cannot bind to is now refused instead of
  used.** The VISA parser accepts any run of non-colon characters in the serial
  slot, so a value arriving there is not necessarily a serial. The admissible
  set — letters, digits, dot, underscore, hyphen — now lives in
  `debug/probes.py` as `BINDABLE_SERIAL_RE`, and both backends check it before
  building a command line. `/debug/connect` checks it at its boundary too, so a
  malformed request is answered `400` before anything is stopped or started,
  with the backend checks left as the backstop for other callers. Every serial
  in the field already satisfies this, so no live probe changes behaviour, and
  the pidfile and logfile helpers have named their files after the same set
  since 0.43.0.

- **`GET /download-file` builds its `Content-Disposition` from the path it
  resolved.** The header previously interpolated the raw query parameter. It
  now uses the basename of the allowlist-checked path, with the three
  characters a header value cannot carry — carriage return, line feed and
  double quote — reduced to `_`; a filename may legally contain all three.
  Spaces and everything else are untouched, so a download keeps the name the
  user recognises. The `:9000` twin already delegated escaping to Flask and is
  unchanged.

- **A detached job's registry directory is now checked to be inside the
  registry at the point it is built.** `/python/attach`, `/python/continue`,
  `/python/breakpoint` and `/python/kill` name that directory after a
  `lager_process_id` taken from the request body. Each already parses it as a
  UUID first and that remains the real defence, but the join itself lived in a
  shared helper, so nothing local to those handlers said where the result was
  allowed to land. Each now joins under `PROCESS_REGISTRY_DIR` and refuses a
  result outside it, and `process_dir_for` carries the same check for the
  callers that build an id rather than receiving one. No path changes for a
  valid id.

  The repetition is deliberate, for the reason `box/lager/util/paths.py`
  records: a containment check is only credited to the function that performs
  the join, so folding these four back into the helper would leave the code
  correct and the analysis blind.

- **A net's J-Link script and OpenOCD cfg are now checked to be inside the
  debug runtime directory at every point one is built, opened or removed.**
  Both are named after a net name that comes from user config. `_net_slug`
  reduces it and remains the real defence, but the joins lived in
  `script_path_for_net` / `config_path_for_net`, so none of the functions that
  actually write, read or delete those files said where the result was allowed
  to land.

  The root moves to `debug/probes.py` as `RUNTIME_DIR` — the lowest layer the
  debug modules share — and the two path templates split into that root plus a
  basename, so the check has a constant to name. Builders, the two `clear_*`
  functions and every site in `debug/service.py` now join under it and refuse a
  result outside it. `debug/jlink.py` and `debug/gdbserver.py` gained the same
  check on the script path they accept; `chip_erase` and `flash_device` did
  too, where previously any path with a `None` default was accepted.

  No path changes for any valid net name.

- **`debug/jlink.py` keeps its own copy of that root, and a test now pins it.**
  Three tests load that module standalone so the box suite need not import
  pyvisa and the hardware drivers to check argv assembly, which means the
  module cannot import the shared constant — not from `.probes`, and not from
  `lager.*` either, since that executes `lager/__init__.py`. The duplication is
  deliberate; `test_debug_script_root.py` fails if the two drift, and also if
  someone reintroduces an import that would break the standalone load.

- **Paths named after a client-supplied value are now checked to be inside
  their own directory at the point they are built.** Three places do this: a
  binary name on `/binaries/add` and `/binaries/remove`, a VISA address used as
  a device-lock key, and the firmware staged for a DFU run.

  `_validate_name`, the lock-key slug and the DFU suffix pattern each stay as
  they are and remain the real defence. What was missing is local: the joins sat
  in helpers, so the functions that open, chmod or remove those files said
  nothing about where the result was allowed to land. Each now joins under its
  own root and refuses a result outside it, and the DFU staging file is checked
  against the directory `tempfile` actually used before it is removed.

  No path changes for any valid input. A binary name with a space, a `+` or
  parentheses still works, which the new tests pin -- the accepted set has to
  stay wider than the check's own character needs, because the CLI forwards the
  basename of whatever local file it was given.

- **`serial_id` checks the sysfs path it builds from a caller-supplied tty.**
  `identity_for_tty` is reachable from a net-save payload, and reduces its
  argument with `basename(realpath(...))` before joining it under
  `/sys/class/tty`. That reduction is what prevents an escape; the containment
  check now states it where the join happens. The helpers it calls walk outward
  into `/sys/devices` by design, so the check belongs at that entry point rather
  than in each of them.

- **A failed `/invoke` no longer returns the box's stack trace to the caller.**
  Three error paths on the hardware service put `traceback.format_exc()` in the
  response body alongside the message. The message stays -- it is the diagnosis
  the CLI shows, and `cli/core/net_helpers.py` renders it verbatim -- but the
  trace now goes only to the box log, which is where the adjacent
  `logger.error` was already sending it. Nothing rendered the `details` field
  at a user: `nets/device.py` documents it as log-only and its `__str__`
  returns just the message. These were the only three places in `box/` where a
  trace reached a response.

## [0.44.0] - 2026-08-28

### Added

- **A release-note template, and a partial convention to hold it.**
  `docs/source/release-notes/_template.mdx` carries the section order and the
  STYLE.md rules that apply by hand, because the release-notes archive is
  deliberately outside the gate: a note records what shipped on a date, and
  editing one makes the archive disagree with itself. `tools/check_docs.py` now
  treats an underscore-prefixed page as a partial and exempts it from the nav
  and release-notes checks, which is Mintlify's own convention and the one case
  where "not in docs.json" is the intent rather than the defect.

- **The Net-Manager Add screen now makes LabJack I2C/SPI default pins
  obviously changeable.** Users read `Ch: FIO4-FIO5` on an available I2C net
  as a fixed assignment and didn't discover the pin-picker dialog behind the
  Add button. Three changes, all in the TUI:
  - The Add screen carries a hint line saying the pins can be changed.
    Warnings and the hint render as compact single-line notices in one
    block with a `✕ Dismiss` button, so they can't crowd the net list out
    of view.
  - A LabJack I2C/SPI row's `[✎]` button now opens a combined editor —
    name field plus the pin dropdowns — instead of the rename-only dialog,
    so the net can be fully configured while selecting nets instead of
    only after pressing Add. Nets edited this way aren't re-prompted for
    pins during the add; rename validation is shared with the plain
    rename dialog, which all other net types keep.
  - The pin dialog now prefills with the net's current selection rather
    than always the defaults, and reverting a customized net back to the
    defaults restores the original scanner record (legacy channel string,
    no params) byte-for-byte.

- **The Rust API reference now mirrors the Python one, page for page.** The Rust tab
  was five pages against Python's twenty-seven, and a single 76-line `net-types.mdx`
  table row was the whole counterpart to Python's twenty-four per-instrument pages.
  A reader got one line where the Python reader got a method reference.

  The tab is now 31 pages in the same six-group taxonomy the Python and CLI tabs
  already use: a page per net type (supply, battery, solar, eload, watt, energy,
  scope, adc, thermocouple, gpio, dac, i2c, spi, usb, uart, ble, wifi, blufi, router,
  arm, webcam), the debug surface split into debug, rtt and dfu, and new client,
  errors and async pages. `debug-and-uart.mdx` is retired into `debug`, `rtt` and
  `uart` with a redirect.

  Every page documents the timeout budget, box-version floor and gotchas for its net
  type, none of which were published anywhere before. **All 149 Rust examples across
  the 31 pages are compiled against `lager-net` 0.4.0**, and the API was exercised
  against real hardware on a box running 0.43.0 first, so the return shapes and error
  strings are observed rather than transcribed. Two examples were wrong and were
  caught by that compile pass: `tokio::try_join!` over inline handle constructors does
  not borrow-check, and `std::fs::read(..)?` cannot convert into `lager::Error`.

  Behavior worth calling out, all verified on hardware and previously undocumented:
  `flash()` on a `.bin` infers the STM32 base `0x08000000` and **returns `Ok(())`
  while writing nothing useful** on any other family, so `flash_bin()` is mandatory
  there; `erase()` drops the debugger connection, so a following `read_memory()` fails
  until you reconnect; a per-net safety ceiling caps `set_voltage`/`set_current` but
  **not** `set_ovp`/`set_ocp`; a `bleCommand`/`wifiCommand` capability flag means the
  route is registered, not that the box has BlueZ or `nmcli`; and `state()` returning
  `Ok` does not mean the instrument answered -- check the `error` field.

  `RttStream` is documented as yielding raw HTTP chunked-transfer framing rather than
  clean payload, with interactive RTT recommended instead. Tracked upstream as
  lagerdata/lager-rs#5.

  The Python overview now links across to the Rust SDK, which nothing in the Python
  tab did before.

- **A Python API page for `NetType.Router`.** A router net drives a MikroTik
  access point over its REST API, and its methods include the bench's only
  network fault-injection tooling -- `block_internet`, `block_dns`,
  `block_port`, bandwidth limits and DHCP control -- which is how a test asserts
  what firmware does when the network degrades rather than disappears. None of
  it was documented, and `NetType.Router` appeared nowhere in the docs.

- **`tools/check_docs.py` gates docs against the shipping CLI**, wired into
  `static-checks.yml`. It fails on a dangling nav entry, an unpublished page, a
  release with no notes, a command with no page (or a page for a hidden
  command), and an options table naming a flag no click param declares.

- **A guide for running Lager from CI.** Covers non-interactive sign-in,
  registering the box, and the two checks worth failing a pipeline on: that the
  box is reachable, and that it is running the commit under test. `lager python`
  runs the script on the box against the box's own checkout, so a bench result
  from a stale box is not evidence about the commit that triggered it.

- **`mint broken-links` runs in the static-checks gate**, with anchor checking
  on. Three cross-references had shipped missing the `/source` prefix that every
  published URL carries, each found by hand. Scoped to `docs/source/` -- the
  working notes under `docs/reference/` are not published and carry stale
  relative paths a reader can never follow.

### Changed

- **The Architecture page draws its diagrams, and four of its claims about the
  box were wrong.** Five hand-drawn ASCII block diagrams are Mermaid now, which
  Mintlify renders natively with zoom and pan and themes for dark mode. Several
  had drifted out of alignment: borders that do not close, arrow columns landing
  between the boxes beneath them, and a step list that runs 1 to 10 and then
  jumps to 14.

  Redrawing the internals meant checking them against the source, which is where
  the wrong claims surfaced:

  - `lager supply <net> voltage <v>` posts to `:9000/supply/command`. The page
    described it as a script upload to `:5000`, and named an impl script,
    `cli/impl/power/supply.py`, that does not exist.
  - `:5000` is a `ThreadingHTTPServer`. Flask serves `:9000` and `:8080`.
  - `:8080` is published to the host alongside `:5000`, `:8100` and `:8765`, and
    unpublished only by `--no-publish`, which unpublishes all of them. The port
    table called it container-internal.
  - The old diagram's arrows implied a request chain
    `9000 -> 5000 -> 8765 -> 8100 -> 8080`. The services are peer processes under
    one start script. The only call between them is `9000 -> 8080`, through the
    Device proxy.

  The first three contradicted the `:9000` / `:5000` section the page had just
  gained, which describes `:9000` as the box API and `:5000` as the older
  script-upload path.

  The `saved_nets.json` record is a highlighted `json` block rather than ASCII
  art, and the `--no-publish` caveat is a `Note` so it is harder to skim past
  than the port table it qualifies. The host file listing stays a code block:
  Mintlify's `Tree` component renders nothing at all in the version that builds
  these docs, in every documented spelling, with no error.

- **The prose gate is now a required context, and it can see three rules it
  could not see before.** `tools/check_ste.py` reported zero across the corpus
  while three of its own rules were partly blind, so the zero was a statement
  about the checker as much as about the prose. Each gap was found by a
  conversion batch running against the tool, not by reading it:

  - The `tense` pattern admitted no adverb but `not` between the auxiliary and
    the participle, so `is currently outputting` and `is actually presenting`
    sat in pages that reported clean. Any adverb now counts. The same rule
    treated every `-ing` word as a participle, which would have fired on `is
    nothing` the first time anyone wrote it; the common non-participles are
    excluded.
  - `clean_inline()` ran per source line, so an inline code span opened on one
    line and closed on the next never collapsed to `CODE` and its literal words
    counted as prose. That was the whole of a 33-word `length` violation in
    `usb.mdx` that was not one. Cleaning now happens once, on the joined
    paragraph.
  - `LagerError` and `BoxError` were absent from the emitter set, and their
    `cause=` and `suggestion=` text was never read at all. They print at a user
    exactly as `click.echo` does. They carried 11 banned modals across six
    files.

  Widening the checker surfaced 26 violations in text that had just merged as
  clean, across `cli/errors.py`, `gateway_auth.py`, `config.py`, `_ssh.py`,
  `nets.py`, `battery.py`, `install.py`, `python.py`, `debug/commands.py` and
  one troubleshooting page. All 26 are rewritten. `tools/ste_baseline.json`
  stays empty.

  With the checker honest, the CI step drops `continue-on-error: true`. A
  required context that cannot see three of its rules is worse than no context,
  because it converts "nobody checked" into "the check passed".

- **The CI guide is rewritten around a runner installed on the Lager Box.** The
  published page assumed the runner is a separate machine that reaches the box
  across the network, so every job paid for `pip install`, `lager login` and
  `lager boxes add`, and the box IP became a repository secret. A runner on the
  box removes all three: its label is the box name, the job needs no Lager
  secrets, and a self-hosted runner takes one job at a time, which serializes
  that bench with no `concurrency:` block.

  The page covers both arrangements and recommends the second. It adds material
  the old page had no equivalent for: a firmware build that runs off the bench
  with a `github.sha`-pinned checkout, a flash step that checks its own result
  because a programmer can report a fatal error and still exit 0, a 0/1/2
  exit-code contract that separates a device failure from an infrastructure one,
  a retry wrapper that power-cycles the probe and the DUT between attempts,
  cleanup that runs on cancel rather than only on failure, a matrix generated
  from checked-in bench files, and a gate job that catches a test which is not
  applicable on any bench.

  Every flag, environment variable, exit code and default is verified by walking
  the live click tree rather than by reading the published docs. That found one
  error in the source draft: `lager nets list` does not exist. `lager boxes
  list` does, and bare `lager nets` is the listing form.

- **`architecture.mdx` hands CI to the CI page, and explains why a box answers
  on two HTTP ports.** Its CI section described the separate-host arrangement as
  the only one and carried a second workflow example beside the real one; two CI
  examples in two pages is what let them drift, so one page owns CI now.

  The page gains a short section on the `:9000` / `:5000` split, which the port
  table listed without explaining. `:9000` is the box API and takes all net
  data-plane traffic; `:5000` is the older script-upload path that `lager python`
  still uses; lock state answers on both and the CLI reads `:9000`. The
  consequence a reader can act on was written down nowhere: a box that publishes
  only `:9000` answers `lager nets` and `lager hello`, and fails `lager python`.
  Closes #383.

- **The Python API reference is converted to Simplified Technical English.** All
  60 gated violations across the 14 affected pages of
  `docs/source/reference/python/` are fixed: 43 sentences over the 25-word
  reference cap, 9 unapproved modals, and 8 perfect or progressive tenses. Those
  14 entries leave `tools/ste_baseline.json`, and no budget in the file rises.

  Where a sentence carried four or more coordinate facts it became a vertical
  list, not a shorter sentence -- the three-valued return of `cycle()`, the RTT
  reader's reconnect rules per backend, and the two guarantees `cycle()` gives
  over a hand-rolled `disable`/`sleep`/`enable`. STE prescribes a list past two
  items, and in reference text it states the contract more precisely than the
  running prose did.

  One defect no check could see: `debug.mdx` read `materialised`. The
  American-spelling rule carries no budget, but that stem is absent from the
  checker's word list, so only reading the page finds it.

- **CLI failure messages now say what happened, not what could not happen.**
  `Could not connect to the box` names an outcome that did not occur, and leaves
  the reader to guess which of a dozen causes applied. STYLE.md rule 6 asks for
  the event instead. Every budgeted `modals` and `tense` violation under `cli/`
  is gone -- 108 modals (59 `could`, 41 `may`, 7 `would`, 1 `should`) and 33
  progressive or perfect verb forms, across 130 message and `help=` strings in
  25 files. `tools/ste_baseline.json` drops those 25 entries.

  Each rewrite was read out of its own branch rather than swapped for a synonym.
  The handler already dispatched on `Connection refused`, on a `ReadTimeout`, on
  an `OSError`, so the sentence now carries that. `Could not connect to
  {ssh_host} within 15 seconds` became `The box at {ssh_host} did not answer
  within 15 seconds`, and `Could not determine update state` became `The update
  state is unknown`.

  Two sentences changed more than their wording, because reading the branch
  showed the old one was false. `lager boxes` summarized its failures as `N
  boxes could not be reached`, but that counter also counts a box with no stored
  IP, a bad response, invalid JSON, an old box, and any HTTP error -- boxes that
  answered. It now reads `N boxes did not report a version`, which is true of
  every branch that increments it, and the Status column already names the
  specific reason per box. `lager debug memrd` warned that a start address `may
  be invalid for 32-bit system` on a guard that also fires when only
  `start + length` overflows; it now describes the range.

  Two bodies of text are deliberately untouched. `_CONNECT_FAILURE_SIGNATURES`
  holds three `Could not ...` entries that are match targets for the
  programmer's own output, kept in step with the box, where a reword changes an
  exit code rather than a sentence. `cli/errors.py` carries the same kind of
  text through `LagerError`, which is not in the checker's emitter set and so
  carries no budget; it needs its own pass.

  The `--check`, `--dry-run` and `--user` rows in `docs/source/reference/` move
  with the `help=` strings they mirror, so the published option tables cannot
  drift from `--help`.

- **User-facing prose now follows ASD-STE100, enforced in CI.**
  `docs/STYLE.md` adopts Simplified Technical English: fourteen rules covering
  sentence and paragraph length, active voice, simple tenses only, one
  instruction per sentence with the condition first, the approved modals
  `can`/`will`/`must`, American spelling, one term with one meaning, noun-cluster
  limits, and the shape of a safety warning. STE's Writing Rules are adopted in
  full; its Dictionary is not reproduced, because the approved-word list is a
  licensed ASD specification that a public repository cannot carry. A project
  Technical Names table stands in its place, which is what STE itself expects.
  `tools/check_ste.py` enforces the measurable rules against the published pages,
  the root prose files, and every `help=` string and message the CLI prints.

  The corpus carried two spellings of the product's own name -- `Lager Box` 329
  times and `Lagerbox` 119, on the same pages -- plus a British/American split
  on `behaviour` and `recognised`. Both are now single-valued across `cli/` and
  `docs/`, and both rules carry no budget, so neither can come back. The
  `Lagerbox` spelling was mostly in CLI help and message strings rather than in
  the docs, which is why the sweep spans both trees: the docs quote CLI output
  in sample blocks, so changing one without the other would leave the samples
  wrong.

  The ten `getting-started/` pages are converted, taking that section from 106
  violations to zero on all eight checked rules. The remaining sections carry a per-file budget in
  `tools/ste_baseline.json` that ratchets down as each later batch lands; the
  CI step stays `continue-on-error` until the last one, because a required
  context that nothing can turn red is worse than no context at all.

- **Sixteen `reference/cli/` pages are converted to Simplified Technical English.**
  `battery` through `lager-file` go from 62 violations to zero on all seven gated
  rules: 38 sentences over the 25-word cap, 16 modals outside `can`/`will`/`must`,
  and 8 perfect or progressive forms. Long sentences are split at the clause break
  rather than trimmed, so the articles and `that` clauses STE keeps are still
  there. `tools/ste_baseline.json` ratchets from 103 files to 87 and from 496
  budgeted violations to 440, because all sixteen pages leave the budget entirely.

  Two message strings in `cli/commands/development/debug/commands.py` are
  rewritten with them. The baseline predated the reconnect path
  `_auto_connect_if_needed` gained, so the recorded budget for that file sat one
  modal and one tense below what the file actually carried. Rewriting the two
  strings holds that budget where it was rather than raising it, which the
  ratchet does not allow.

- **Fourteen `lager` command reference pages are converted to Simplified
  Technical English.** `locking`, `login`, `nets`, `python`, `router`, `scope`,
  `ssh`, `ssh-setup`, `supply`, `uninstall`, `update`, `usb`, `watt` and
  `webcam` go from 79 budgeted violations to zero on all seven gated rules: 54
  sentences over the 25-word reference cap, 13 uses of a modal STE does not
  approve, and 12 perfect or progressive verbs. `tools/ste_baseline.json` drops
  all fourteen files, taking the corpus budget from 380 violations across 73
  files to 301 across 59.

  Several of the long sentences were vertical lists that lost their formatting.
  The longest ran to 54 words, and one carried three semicolon-joined clauses;
  those are now lists or separate sentences rather than shorter run-ons.

  Two fixes sat on lines that `tools/check_docs.py` reads as the page's
  assertion that a flag exists -- `--cs`/`--sck`/`--mosi`/`--miso` on `nets`,
  and `--check` on `update`. Those lines keep every `--flag` token and only
  their description text changed, so the flag check still sees the same set of
  declarations. The `nets` caveat that made its line too long moved into the
  paragraph below it, which already describes how pins behave.

- **The Rust API reference is converted to Simplified Technical English.** All 31 pages
  under `docs/source/reference/rust/` now report zero on `terms`, `spelling`, `modals`,
  `length`, `tense`, `conjunction` and `paragraph`, down from 80 violations across 24 of
  them (49 length, 17 tense, 14 modals). These are reference pages rather than
  procedure, so the sentence cap is STE's 25-word descriptive limit and not the 20-word
  procedural one.

  Rust type, trait and method names are Technical Names under rule 7 and are always
  approved, so `DebugNet`, `RttStream`, `NetType` and every method signature read as
  they did. The `lager-net` version pins are untouched. Four sentences that were really
  lists -- the net-type catalogue, the `NetRecord` fields, and the BluFi and debug
  timeout budgets -- became bullet lists under rule 14 rather than tables, so every item
  is still measured by the checker.

  Four modals took no substitute, because `can`, `will` and `must` would each have
  stated something false. A URL captured on one network *sometimes* resolves from
  another, and a recommendation to mark hardware-only tests `#[ignore]` is not an API
  requirement that anything enforces. Rule 6's own worked example replaces such a modal
  with what actually happens, and that is what these do.

  Two defects here were invisible to `tools/check_ste.py` rather than reported by it.
  Its tense pattern allows only `not` between the auxiliary and the participle, so
  `is currently outputting` in `dac.mdx` and `is actually presenting` in `battery.mdx`
  sat in pages that reported clean; both are now simple present. Its `clean_inline()`
  runs per source line, so an inline code span hard-wrapped across a newline is never
  collapsed and its literal words count as prose -- which was the whole of a 33-word
  violation in `usb.mdx`. Reflowing that span onto one line clears it with no change to
  the prose, and the error message the crate emits stays character-for-character
  identical. The same latent wrap in `dfu.mdx` is reflowed as well.

  `passive` stays report-only per rule 4, and the CI step stays `continue-on-error`
  until the last batch lands.

- **The root prose files and the MCP and supported-instruments pages now read as
  Simplified Technical English.** `README.md`, `CONTRIBUTING.md`,
  `RELEASE_PROCESS.md`, `docs/README.md`, `test/README.md`,
  `test/CONVENTIONS.md`, `test/COVERAGE.md`, the two `reference/mcp/` pages and
  `supported-instruments.mdx` go from 82 violations to zero on every gated rule:
  62 sentences over the 25-word cap, 11 uses of `should`/`may`/`could`/`would`
  where `can`, `will` or `must` is meant, and 9 perfect or progressive tenses.
  Five run-on inventories that had lost their list formatting are vertical lists
  again. `tools/ste_baseline.json` drops from 35 files and 221 budgeted violations to
  25 and 139. Two British spellings the checker's word list does not carry,
  `labelled` and `analyses`, are also corrected.

  No instrument name, model number or address string changed:
  `supported-instruments.mdx` is what the CLI is checked against, so a rename
  there would make the docs disagree with what the CLI prints. The counts in
  `test/COVERAGE.md` are machine-checked and untouched; only its prose moved.

- **21 `Dexarm` methods and both `Wifi` methods gained docstrings.**
  Introspection uses a docstring's first line as a method's description, so an
  undocumented driver method reaches an agent as a name with no explanation.

- **The Release Notes navigation was a single flat list of 158 entries.**
  Grouped into five version ranges.

- **Bench wiring fixtures are documented.** A permanent wire from DP821 CH2's
  output to a USB-202 ADC input existed for a check whose repository variables
  were never set, so it had never run and nothing recorded that the channel had
  anything attached. The supply suite asserts that channel is unloaded, so the
  wire presented as an intermittent per-channel instrument fault. The bench
  README now carries a fixture table, on the principle that an undeclared wire
  reads as a hardware failure.

### Fixed

- **Per-probe runtime file paths are now built from a validated serial.** The
  pid and log files for a debug probe are named after its USB serial, which is
  read from a field of a net's VISA address that is permissive about what it
  accepts. That value is now reduced to characters that cannot alter the shape
  of a path, through one shared helper rather than the near-copies of the idea
  that had grown up separately, and each site then checks that its own join
  stayed in its own directory. The sysfs lookup in `diagnose` that reads the
  same field gets the same treatment.

  The check is repeated at each site rather than shared, which is worth knowing
  before someone tidies it away: a static analyser recognises a path guard only
  inside the function that builds the path, so folding those lines into a
  helper leaves the code correct and the analysis blind. The helper's docstring
  records that, because the tidier version is the tempting one.

  An ordinary alphanumeric serial produces the byte-identical filename it did
  before, so a box that upgrades while a debug session is live still finds its
  running gdbserver; a test pins that. Probe identity is unaffected -- slot
  assignment still matches on the raw serial, because this is a path concern
  and not an identity one.

- **Removed an unused `/pip` endpoint from the box python service.** Its only
  caller addressed a port and path the box has never served, so both halves
  were dead code. Boxes should be updated to a release containing this change.

- **A bench check stopped retrying past a box bounce, because the prose pass
  reworded the message it greps for.** `test/integration/infrastructure/box_config.sh`
  decides whether `lager box config validate` failed to reach the box by matching
  `could not connect to the box|may be offline` in its output. The Simplified
  Technical English pass rewrote both strings in `cli/errors.py` to "The connection
  to the box failed" and "The box is offline", so the match could no longer
  succeed.

  Nothing went red. That suite does not run in CI, so the change shipped through
  22 green checks. The failure mode is worse than an error: the retry never fires,
  and the test then records a verdict about a box that was still coming back from
  the section-3 bounce -- the defect class the comment above that function cites
  issue #283 for.

  The pattern now matches both wordings. A probe that asks whether the box was
  reachable only becomes more reliable by accepting more spellings, and an older
  CLI still emits the original pair. The comment says who has to update it next.

- **A box install failed at the firewall step once the port allowlist held
  ranges.** `secure_box_firewall.sh` writes its per-interface allow rules as
  `ufw allow in on <iface> to any port <port>`, naming no protocol. ufw refuses
  a port range spelled that way -- `Must specify 'tcp' or 'udp' with multiple
  ports` -- so the first range aborted the script under `set -e` and
  `lager install` exited 1 having configured nothing. The allowlist held only
  single ports when those rules were written, which is why the omission went
  unnoticed until the debug port ranges were added to it.

  The rules name `proto tcp` now, on all four interfaces rather than only the
  one that reports first. TCP is what `start_box.sh` publishes, and a test pins
  both halves of that so neither can move alone.

  The script disables and resets ufw before writing the new rules, so a failure
  anywhere in between left the box with the firewall off and no rules at all,
  reported as nothing more specific than `Deployment failed!`. It now restores a
  deny-incoming policy with SSH allowed, prints which half is configured and
  which is not, and keeps the failing exit code.

- **A `lager python` connection error printed the literal `{box_ip}`.** The hint
  that follows `Connection refused by box` was a plain string rather than an
  f-string, so it told the reader to run `ssh lagerdata@{box_ip} "docker ps"`
  with the braces intact. It interpolates now.

- **A debug command no longer proceeds against a target that is not there.**
  `/debug/status` reported a single `connected` boolean that meant "the
  gdbserver process is alive", and `_auto_connect_if_needed` returned on it
  without touching the target. On a box where the server outlives the part,
  `flash`, `reset`, `erase`, `memrd` and the RTT paths all ran believing they
  were connected. #344 fixed the erase verdict at one call site by reading the
  programmer's output; this is the cause underneath it.

  The endpoint now reports `gdbserver_running` and `target_attached`
  separately, and `lager debug <net> status` prints both. `connected` stays,
  pinned to its old meaning -- a live server -- so an older CLI against a newer
  box behaves exactly as it did rather than silently changing what the field
  means.

  `target_attached` is a tri-state, and the third value carries weight. A box
  older than this change, a probe refused because a debugger already holds the
  session, or a probe that timed out all yield "could not establish", which is
  not the same as "absent" -- reading it as absent would tear down sessions
  that were working. The CLI falls back to server liveness there, and `status`
  prints `Unknown`.

  Reading the target costs a GDB round trip, and `/debug/status` is called by
  every debug subcommand, so the wire read is opt-in per request. The free
  check -- the server's own logfile, using the same predicate #344 established
  -- always runs.

- **`connect()`'s target verification checked the wrong thing and was never
  read.** It issued `monitor version` and accepted any console reply as proof,
  but that is the gdbserver answering about itself, which it does with no part
  attached. The value was also discarded: nothing read `target_verified`, and
  `/debug/connect` does not route through the function that sets it. It now
  uses the same predicate `/debug/status` reports, so "attached" has one
  definition instead of two.

- **The Python API reference documented a key `status()` does not return.** It
  showed `status.get('connected')`; the method returns `running`.

- **`docs/package.json` ran `mint build`, a subcommand the Mintlify CLI no longer
  has.** `docs/vercel.json` pointed its `buildCommand` at that script and expected
  the output in `.mintlify`. Nothing consumed either file: docs.lagerdata.com is
  built and served by Mintlify's own hosted platform, which deploys from `main`
  through the Mintlify GitHub app. `vercel.json` is deleted, and the scripts are
  now the commands that actually work -- `dev`, `validate` and `broken-links` --
  each pinned to the same mint version `static-checks.yml` pins, so a local run
  and CI cannot disagree. Closes #374.

- **The scope's `SUPPORTED_USB` key was spelled `Rigol_MS05204`, with a zero where
  the letter O belongs.** The instrument is the MSO5204, as
  `rigol_mso5000_defines.py` and the docs both have it, and the misspelling was
  user-visible in `lager instruments` and `lager nets list`. The key is renamed in
  all three tables that carry it (`SUPPORTED_USB`, `CHANNEL_MAPS`,
  `INSTRUMENT_NET_MAP`).

  The instrument name is persisted verbatim in every saved net record, so boxes
  provisioned before this change still hold the old string. `canonical_instrument()`
  maps it to the new spelling at each of the exact-key lookups that consume a saved
  value, so those records keep working with no migration of `saved_nets.json`. The
  distinction matters: a saved net whose instrument no longer matches a table key
  does not fail loudly, it silently loses whatever restriction that key carried.
  Closes #373.

- **`lager://reference/Router` returned zero methods, and so did `Logic`, `Arm`,
  `Webcam` and `Wifi`.** `api_reference.py` introspects a driver class per
  NetType so the agent-facing reference stays in lock-step with the real
  drivers, but a NetType absent from the map is never introspected at all --
  and nothing checked the map in that direction, so ten of `NetType`'s
  twenty-four members had no entry.

  `Router` was the expensive one: `MikroTikRouter` has 37 public methods
  including the bench's only network fault-injection tooling
  (`block_internet`, `block_dns`, `block_port`, bandwidth limits, DHCP
  control), which is how a test asserts what firmware does when the network
  degrades rather than disappears. None of it was visible to an agent.

  Curated entries are added for `Router`, `Arm`, `Webcam`, `Wifi`, `Analog` and
  `Logic`. `Analog` and `Logic` are hand-written for the same reason `Debug`
  is: `Net.get()` returns a bare `Net` proxying to the instrument over RPC, so
  introspecting the mapper would replace the curated list with nine
  undocumented local helpers. The raw saved-net roles are added to the alias
  map too -- `plan_firmware_test` looks entries up by role, so without them the
  new entries would have been reachable only through the resource URI.

  A guard test now asserts every `NetType` either has an entry or appears in an
  explicit exclusion list with a stated reason, which is the check that was
  missing. Verified against MCP Python SDK 2.1.1: `lager://reference/Router`
  returns 37 methods, and `lager://guide/api-quick-reference` renders all six
  new types. Closes #372.

- **Legacy double-booked nets no longer block unrelated adds in the
  Net-Manager TUI.** Boxes that still hold two saved nets on a
  single-channel instrument (e.g. a `battery` and a `power-supply` net on
  the same Keithley 2281S, saved before the one-net-per-chip rule) made
  the Add screen reject every selection with "Only one net may be added
  per Keithley_2281S…", even pure GPIO adds. Both the single-channel and
  mode-exclusive conflict checks now only fire for instruments the current
  selection actually touches.

- **Six CLI messages told the user to run `lager box update`, which does not
  exist.** The `lager box` group carries only `config` and `dut`; the `update`
  spelling was removed in favor of top-level `lager update`, and two comments in
  the source say so. The messages were never updated, so a version-skew warning,
  a lock-support warning, a `diagnose` verdict, a download-file error and an
  `/etc/lager` permission error each handed the reader a command that errors out.
  Three unit tests asserted on the dead spelling and pinned it in place. All six
  messages and all three assertions now name `lager update`.

- **The firewall allowlist that provisioning deploys now matches the ports the
  box publishes.** Two copies of `secure_box_firewall.sh` had drifted, and the
  one carrying the correct debug port ranges was the copy nothing deploys --
  absent from the box image, absent from the wheel, referenced only by a README
  telling operators to run it. The deployed copy admitted `5000 8301 8765 5001`:
  it omitted the GDB/SWO, OpenOCD telnet, OpenOCD TCL and RTT ranges, the MCP
  and hardware-service ports and the box HTTP API, and admitted `5001`, which
  nothing serves. Two previous release notes described this same allowlist being
  brought in line; both changed only the copy that is never deployed.

  There is now one copy. `test/unit/box/test_firewall_port_allowlist.py` parses
  the publish list out of `box/start_box.sh` and the allowlist out of the script
  and fails if they diverge, including the conditionally-published `9000` arm
  that an array-literal read would miss. The script's `--help` renders the array
  rather than restating it, since both its help text and its header comment had
  gone stale against the array in their own file.

  Note the scope. This corrects which ports the allowlist names. It does not
  change how the host firewall treats a container-published port, which is
  tracked separately.

- **`docs/reference/gateway-auth-contract.md` states where MCP stands.** The
  contract defined the box surface as `:9000` and `:8765` and never mentioned
  `:8100`, leaving whether the gateway should front it as an open question
  rather than a decision. It is now recorded as in-fabric only, with the
  reasoning -- the MCP server authenticates nothing itself, deliberately
  disables DNS-rebinding protection, and its opt-in gates extend it to hardware
  control and arbitrary command execution.

- **A second device of the same model no longer disables that whole instrument
  family.** Four call sites -- `nets add`, `nets add-all`, the net TUI and
  `lager instruments` -- each carried their own copy of a hardcoded model list
  and each did something different with it. `nets add` refused with an error,
  `add-all` skipped the family in silence, the TUI computed per-device keys and
  then discarded them, and `lager instruments` hid the devices from its own
  table, so the addresses needed to create their nets could not even be read.

  Whether two devices can coexist is a property of the address, not the model.
  Most instruments carry a unique serial, so two of them get two addresses and
  both stay drivable; a hub that reports no serial is already topology-addressed
  by the scanner for exactly this reason. The check is now "do two present
  devices report the same address", which is right for a model nobody has
  considered yet and stops being wrong for a model the moment the scanner learns
  to address it.

  Two Acronames now yield sixteen usb nets instead of none. A second LabJack T7
  is still refused, because it reports no serial and is not topology-addressed,
  so two of them enumerate as the same string and a net could not say which one
  it meant -- but the message now says that, rather than "unplug extras".

  The silent-skip path was the dangerous one: `delete-all` + `add-all` is the
  documented recovery procedure, and on a bench whose instrument AC power is
  switched by LabJack GPIO nets, skipping the LabJack family takes the bench's
  power control with it and says nothing.

- **`lager arm`'s reference page was un-runnable as written.** `--x/--y/--z` and
  `--dx/--dy/--dz` were documented as positional arguments, so every motion
  example on the page failed. Same for `set-acceleration`.

- **`lager update` documented three options that do not exist.** `--all` and
  `--skip-restart` were removed in v0.18.2 and `--check-jlink` never shipped,
  but the page carried them for eighteen releases along with a walkthrough and
  sample output for a multi-box mode that no longer exists.

- **The MCP page understated the tool surface.** It stated the tools are
  read-only, which holds only while both opt-in gates are off.
  `LAGER_MCP_ALLOW_CONTROL` adds `power_cycle_hub`, which drives hardware;
  `LAGER_MCP_ALLOW_EXEC` adds `box_exec`, `read_file`, `write_file` and
  `list_dir`, exposing arbitrary command execution and file writes to any agent
  that can reach the MCP port. Neither variable was named anywhere in the docs.

- **The Rust pages pinned `lager-net` to a version two breaking releases old.**
  Four sites pinned `"0.2"`; the published crate is 0.4.0, and cargo does not
  resolve `"0.2"` to 0.4.x.

- **Options that shipped but appeared on no page** are now documented: `--json`
  on `adc`, `dac`, `gpi`, `gpo`, `thermocouple` and the `eload`/`energy`
  subcommands; `--volume` on `exec`; `--email`/`--password` on `login`.

- **Reference pages that failed a strict MDX build or linked nowhere.** An
  unclosed callout in the supported-instruments page, and three cross-references
  missing the `/source` path prefix.

- **The `lager wifi` reference page is removed.** The command is `hidden=True`,
  so publishing a page advertised something the CLI conceals.

- **The supply suites wait for the output to reach regulation instead of
  sleeping a fixed interval.** A Rigol DP821 channel does not step to its
  setpoint, and its current readback lags its voltage. Measured on a channel
  wired to an ADC input: 0.25 s after `enable()` reads 2.0 V against a 5 V
  setpoint, and 0.5 s reads 4.5 V, still climbing -- while the current register
  still held a charge transient after the voltage had arrived, reporting
  `V=5.0` and `I=0.24 A` together. The unloaded-current assertion sampled
  exactly that window and failed intermittently on a channel that measures a
  clean 0.0000 A once settled.

  The settle now waits for the ramp to finish and then for the current readback
  to stop changing. Deliberately not for it to fall below any threshold -- that
  would assert the very thing the caller is about to test, so a genuine steady
  load still fails. Waiting on voltage alone is insufficient (the current lags
  it) and waiting on current alone is worse (before the ramp starts it reads
  0.000 and looks settled immediately), so both conditions apply, in order. An
  unsupported query falls back to a plain sleep rather than taking a hardware
  suite down.

  `MAX_UNLOADED_CURRENT` is unchanged at 0.1 A. It was never the problem: both
  channels satisfy it comfortably once the output has settled, and a
  range-relative per-channel bound is unnecessary -- a 1.5 s-settle sweep across
  1/2/5/7 V read exactly 0.0000 A on both channels at every setpoint, 96
  samples with zero spread.

  The same fixed-settle exposure in the USB-202 supply-into-ADC check is fixed
  the same way; it would otherwise have started failing on tolerance the first
  time that check was enabled.

- **The box no longer advertises host URLs it does not publish.** `start_box.sh`
  printed its entire `Services running:` summary unconditionally, including the
  MCP line's `http://<box-ip>:8100/mcp`, on a box started with `--no-publish`.
  That mode publishes none of the container's service ports: the container joins
  `lagernet` either way, but `PORT_PUBLISH_ARGS` is empty, so a reverse proxy on
  that network owns the host ports and nothing is listening on the host at 8100.
  Every `<box-ip>:<port>` in that banner was therefore wrong for precisely the
  deployment it was describing. The summary now states which mode the box is in,
  and the MCP line points at the lagernet address rather than the box IP.

  The MCP server itself was never at fault and needed no change -- it binds
  `0.0.0.0:8100` inside the container in both modes and answers normally on
  lagernet. This was only ever a question of reachability, and of six
  documentation sites asserting a reachability that a proxied box does not have:
  the module docstring in `box/lager/mcp/server.py`, the agent-facing run guide
  in `box/lager/mcp/resources/guide.py` (which told agents to identify the box by
  the IP they connected on, illustrated with the published form), the box service
  table in `box/README.md`, the MCP section of the top-level `README.md`, the
  connection example in the MCP reference, and the port table in the architecture
  guide, whose "Exposed" column described the published case as though it were
  the only one.

- **`LAGER_DISABLE_UART_SERVICE` now actually frees port 9000.** The flag exists
  so a box can leave 9000 to another service. `start-services.sh` honoured it and
  declined to launch `box_http_server.py`, but `start_box.sh` published
  `-p 9000:9000` unconditionally, and docker-proxy binds a published port whether
  or not anything listens behind it. The port therefore stayed occupied and the
  flag delivered none of what it exists for. `start_box.sh` now reads the same
  value out of `BOX_CONFIG_ENV`, with the same `1|true|yes` rule
  `start-services.sh` uses, and declines to publish the port; the startup banner
  stops promising 9000 in that case.

  The integration check could not have caught this -- it only `pgrep`s for the
  process inside the container, which was already correct. It now also asserts
  the host port is free.

- **`lager box config apply` says what the container-side package steps did.**
  `_bounce_container_rc` captures `start_box.sh`'s transcript and re-emits lines
  only when the run exits 3, keeping only `[ERROR]`-prefixed ones, so a
  successful apply printed nothing whatsoever about pip, cargo or npm. A step
  that installed three crates and a step that found none to install were
  indistinguishable from the CLI, which is how a suspected silent no-op survived
  three rounds of triage.

  Each step now reports what it did or why it did nothing, and apply relays those
  lines on success, bounded and de-duplicated the way the error relay already is.
  Worth naming the asymmetry this closes: apt and sysctl are applied host-side by
  the CLI before the bounce and print their failures directly with a repair hint,
  while pip, cargo and npm run inside `start_box.sh` and reached the operator only
  as an exit code.

- **The cargo integration check asserted a path that does not exist on the box.**
  `CARGO_HOME` is `/opt/rust/cargo`, set in `box.Dockerfile` and backed by the
  `lager-cargo` volume, so `cargo install` writes there and never to
  `$HOME/.cargo`. `/home/www-data/.cargo` is absent entirely, so the assertion on
  `/home/www-data/.cargo/bin/` could not pass for any crate, installed or not. It
  now checks the real path, drops the login shell that `start_box.sh`'s own cargo
  loop documents as dropping `/opt/rust/cargo/bin` from `PATH`, and prints the
  directory listing on failure so a future run can tell "cargo did not install
  it" from "we looked in the wrong place".

- **`lager logic measure` / `trigger` / `cursor` can resolve a logic net again.**
  All sixteen actions failed with `Error: Invalid Net: <net>` against a real
  logic net. `cli/impl/measurement/scope.py` is the consolidated worker for both
  the scope and logic families -- its dispatch tables already register every
  action either sends -- but its two net-resolution helpers were hardcoded to
  `NetType.Analog`, and `Net.get` matches on type equality, so a net whose role
  is `logic` could never resolve there however it was addressed.

  The role is known unambiguously at the CLI layer, which validates the net
  against it before dispatching, so it is now passed down in the command
  envelope and the worker resolves under the type that role maps to. A CLI that
  predates the key keeps working: the worker defaults to `scope`, which is the
  behavior it had previously.

  A second, independent path to the same dead end is fixed with it:
  `get_net_info` filtered saved nets on `role == "scope"`, so it returned `None`
  for a logic net, which made `is_rigol()` and `is_picoscope()` both false and
  the basic-op dispatchers report `not found or not a scope net`.

  This is the same defect as the one `cli/impl/power/enable_disable.py` was
  fixed for, one layer over. `lager logic` had been dispatching to two workers
  holding two contradictory type constants; they now agree, and
  `test/unit/box/test_logic_net_type.py` pins both.

  Note the Rigol mapper needed no work: every measurement and trigger method
  already branches on the net's type and maps a logic net to `D0`-`D15`. Only
  the lookup was wrong.

- **The thermocouple page published at `/reference/cli/tc`** while the command
  is `lager thermocouple`. Renamed, with a redirect from the old path.

## [0.43.0] - 2026-08-25

### Added

- **`DebugNet.halt()` stops the target where it is, without a reset.** OpenOCD
  only. `reset(halt=True)` runs OpenOCD's `reset halt`, which pulses nRESET and
  re-enters through the reset vector; on a part executing in place out of QSPI
  that re-runs the bootloader rather than stopping on the image just
  programmed. `halt()` issues a bare `halt`, so XIP is left holding what was
  written. It is the operation the self-heal path already assumed existed when
  it documented why a DA1469x must not be auto-reattached unhalted.

  J-Link has no standalone halt-in-place primitive -- `reset_device` and
  `gdb_reset` both reset first -- so on that backend the call raises and names
  the halt-first `.JLinkScript` as the supported route.

- **`connect()` accepts `halt`, `openocd_config` and `jlink_script`.** `halt`
  was pinned to `False` on the OpenOCD path even though the underlying
  gdbserver call has always taken it; it is documented as reset-then-halt, with
  a pointer to `halt()` for the other meaning. The two script kwargs are the
  unambiguous per-backend forms of `script`, for a base64 blob that carries no
  filename to classify.

- **FTDI GPIO, I2C and SPI nets can address a specific channel on a
  multi-channel adapter.** A net may now carry `params.interface`, taking
  `A`-`D` or `0`-`3` -- the same vocabulary debug nets already accept as the
  `@A` suffix on their device field. Previously all three drivers hardcoded
  `ftdi://ftdi:232h[:serial]/1`, so interface A was the only channel any of
  them could ever open, and a board wiring comms to one channel and control
  lines to another could not be driven at all.

  Which channels are legal is not uniform, and is enforced per net rather than
  per instrument. I2C and SPI are MPSSE protocols, and on an FT4232H only
  channels A and B have an MPSSE engine; asking for C or D now fails at net
  construction naming the channel, instead of somewhere inside pyftdi. GPIO
  runs as asynchronous bitbang, needs no MPSSE, and works on all four -- which
  is what makes an FT4232H's C and D usable for control lines.

  Two things that only surface once a second channel is reachable are handled
  with it: the GPIO state cache now keys on interface as well as device, so
  AD0 on channel A and AD0 on channel B stop sharing an entry and clobbering
  each other between CLI invocations; and ACBUS pins (8-15) are refused on the
  FT4232H, whose channels are 8 bits wide with no ACBUS at all.

  `FTDI_FT4232H` accordingly gains the `spi`, `i2c` and `gpio` roles its
  siblings already advertised.

### Changed

- **`DebugNet.connect(script=...)` documents that an OpenOCD override must be
  a complete cfg.** The launch line still carries lager's own
  `ftdi channel <N>` for a net with a probe channel, and that command is not
  recognized unless a cfg has selected the ftdi adapter driver -- so a
  fragment holding only, say, `adapter speed 1000` dies at startup with
  `invalid command name "ftdi"`. The docstring implied a small standalone cfg
  would do.

### Fixed

- **`/etc/lager/ref` was never written when the box was already up to date.**
  `lager update` records which ref produced the box's code so `lager hello`
  can distinguish a branch deploy from the release tag it shares a version
  number with. That write sat on the pulled path only: a run that found the
  box already at the target version exited several hundred lines earlier, so
  it never happened.

  That is the case the file matters most in -- a re-run against a box whose
  ref file is missing or stale is exactly when someone is trying to find out
  what the box is running. And because the documented way to confirm a branch
  deploy took is that `lager hello` names a ref, its absence reported failure
  for a deploy that had succeeded. `/etc/lager/version` had the identical bug
  on the identical branch and was fixed once already; the two writes are now
  pinned together by a test so a third such file cannot repeat it.

  Note the file is written by the CLI doing the deploying, not by the box, so
  a box deployed by a CLI predating this feature has no ref file however many
  times it is updated. Put the host CLI on the newer version first.

- **"SSH key not configured for this box" on a box where the key was
  installed and working.** Two independent defects, both in reading a probe
  that deliberately has three outcomes -- installed, not installed, and
  couldn't tell.

  The probe greps the box's `authorized_keys` rather than inferring
  installation from a successful login, but it did not offer the lager key to
  the SSH that carries the query. On a machine whose default identities the
  box does not accept, and where the key is not loaded in the agent, nothing
  usable was offered, so the probe could not connect and honestly answered
  "couldn't tell" about a box it was perfectly able to answer for. It now
  passes the key with `-i`, which widens the identities tried rather than
  narrowing them -- any other working credential is still accepted.

  That is the whole of the original defect, and fixing the probe fixes it:
  a box that has the key now answers "installed" rather than "couldn't
  tell". The pre-flight gate in `lager update` accordingly requires a
  confirmed key -- `is True`, explicitly, rather than the bare truthiness it
  used before, which silently meant the same thing while reading as though
  no decision had been made.

  Reading "couldn't tell" as good enough was tried and is worse than the bug.
  A box with no key cannot authenticate at all, so on a real fleet absence
  arrives as "couldn't tell" far more often than as a definite no -- a
  definite no needs some other identity to log in and the key search to then
  miss. Waving it through reported "SSH key works" about a box that never
  authenticated, dropped `--check` from exit 2 to 1, replaced the actionable
  message with a bare permission-denied several steps later, and removed the
  only path that offers to install a key. "Couldn't tell" and "not installed"
  differ in what can be claimed, not in whether a usable key exists, so both
  now take the setup path -- and when the box could not be reached, the
  output says that rather than asserting the key is absent.

- **A box deployed from a branch now says so.** After
  `lager update --version <branch>`, `/etc/lager/version` was left unchanged
  and `lager hello` reported the same version string as before the deploy, so
  a box running a branch was indistinguishable from one on the release tag by
  any means the CLI offered. The only on-box trace was `/etc/lager/build-hash`,
  which is opaque and surfaced nowhere.

  The idempotence guard in `write_box_version_file` was not the bug. A branch
  whose `__version__` has not been bumped past the last release serializes to
  a string identical to the release tag's, so the guard correctly saw
  unchanged content. The bug is that the file records a version *number*,
  which carries no information about which ref produced it -- v0.36.2 and
  main-thirteen-commits-later are the same bytes.

  `lager update` and `lager install` now write `/etc/lager/ref` as
  `<ref>@<sha>` (`main@85c1b64`), the box reports it from `/status`, and
  `lager hello` prints it flagged when it is not a release tag:

  ```
  Version: 0.36.2 (main@85c1b64 -- not a release build)
  ```

  `lager boxes` names the ref in the version column for the same reason, since
  across a fleet that is how a box gets left on a branch and someone else runs
  a test against it believing it is on the release. The SHA matters as much as
  the branch name: "main" alone is not reproducible once main moves.

  A sibling file rather than a third field in `/etc/lager/version`, because
  four readers parse that file with `split('|', 1)` -- box_http_server's
  `/status`, the python service's `_read_box_version`, `mcp/config.py` and
  `mcp/engine/bench_loader.py` -- and a third field would have landed inside
  `updater_version` on every one of them.

  Boxes that predate the file report no ref and read exactly as they did
  before, rather than gaining an empty parenthetical they cannot fill.

- **`DebugNet.connect(script=...)` was ignored under the OpenOCD backend.** No
  error, no warning, no log line: the script was written to disk and then never
  read, because only the J-Link path passes it downstream. A caller passing a
  per-run attach script in-process -- the way a CI job avoids mutating shared
  box state with `lager nets set-script` -- got a run that silently used
  whatever attach sequence the net already had.

  `script` now works on both backends. A `.JLinkScript` is executed by the
  J-Link DLL and an OpenOCD `.cfg` is TCL read by the daemon, so the same file
  cannot serve both; the override is classified by extension, then by content,
  exactly as `lager nets set-script` already classifies one, and routed to
  whichever backend it is for. A script handed to the wrong backend now raises
  naming both formats, as does one that cannot be classified -- neither is
  routed on a guess. Invalid input (a missing path that is not valid base64)
  is still ignored, as before.

  Per-connect overrides are written to a per-net path rather than the box-wide
  cfg that the net record and the HTTP debug service share, so one session's
  override cannot reach another net, and `disconnect` clears it -- the same
  scoping J-Link scripts received in v0.38.0.

- **`gpio`, `i2c` and `spi` nets on an FT2232H could not be opened.** The
  instrument has advertised all three roles for as long as the role table has
  existed, so `lager nets add` accepted them; but the drivers addressed the
  device as `ftdi://ftdi:232h:...`, and `232h` is the product selector for the
  FT232H (PID 6014). It does not match an FT2232H (6010), so every such net
  failed to find its device. The part is now selected from the PID already
  present in the net's own address, which had been parsed and discarded.

- **An FTDI net whose address was written as a full `ftdi://` URL had it
  silently discarded.** The address was recognized as "not a serial number"
  and then dropped, with the hardcoded URL rebuilt over the top -- so a user
  who spelled out exactly which device and channel they wanted got interface A
  of the first FT232H instead. Such an address is now used verbatim.

## [0.42.0] - 2026-08-25

### Added

- **The weekly bench run now exercises the `lager supply` and `lager battery`
  CLI surfaces against real instruments.** `test/integration/power/supply.sh`
  (59 checks) and `power/battery.sh` (86) predate the bench having CI at all
  and had never run inside it, so a regression in either surface would have
  shown up only when someone happened to run one by hand.

  Serving them means `Bench: Extended` is no longer a dark-bench workflow: it
  gains the relay-net self-heal and AC-relay power steps from `Bench:
  Integration Tests`. The bench is energized for the two power suites only and
  returns to dark before the infrastructure suites, so those still run under
  the conditions their baselines were measured in.

  The relay steps are `continue-on-error` here rather than the hard gate they
  are in the nightly. There, failing fast is right because every suite needs an
  instrument; here five suites need none and have been running green weekly, so
  a dead relay must not take them with it. A relay failure still fails the job,
  through the same aggregation gate that already covers every suite.

### Fixed

- **`lager debug <net> erase` no longer reports "Erase complete!" when nothing
  was erased.** With the probe enumerated but the target unreachable over SWD
  -- unplugged, unpowered, or held in reset -- the command printed
  `Erase complete!` in green and exited 0 over a part it had never touched.
  The only hint anything was wrong was a yellow `Failed to reconnect after
  erase` warning printed *after* success had already been reported.

  This is the defect fixed for `flash` in v0.34.0, on the command next to it.
  `/debug/erase` answers 200 whether or not the probe ever attached -- the
  box's `chip_erase()` is a generator that yields J-Link Commander's stdout and
  carries no success channel, exactly like `flash_device()` -- and the CLI
  printed its success line without ever reading that text. Short of an HTTP
  error the command could not fail. The OpenOCD paths were already strict
  (`Da1469xLoaderError` and `OpenOcdRpcError` both surface as 500), so this was
  the J-Link backend only.

  Both halves now check. The box refuses to answer 200 for a session whose
  output shows it never attached, and the CLI takes its own verdict from the
  programmer's output, so a current CLI reports the failure correctly against a
  box that has not been updated yet.

  `flash` erases by default, and that pre-erase step discarded the box's reply
  entirely and printed `Erase complete!` unconditionally. It now takes the same
  verdict, and stops before programming a part that was never reached.

  As with `flash`, output matching nothing keeps its existing meaning, so an
  older box or a backend we have not characterised is never newly reported as
  failing.

  Confirmed against hardware: a J-Link Plus on an nRF5340, board unpowered,
  probe still enumerated. The box answered HTTP 200 with
  `status: erase_complete` for a session whose own output read
  `Error occurred: Could not connect to the target device.` -- twice, because
  `chip_erase()` runs `connect` then `erase` and both failed. Nothing was
  erased. A successful erase on the same bench still reports success, and its
  output carries a `CPUID register:` line one careless substring match away
  from a failure signature, which is why matching is whole-line.

  One deliberate asymmetry, because the two are easy to conflate: the predicate
  that decides a *verdict* is stricter than the one that triggers the flash
  path's *retry*. `Could not read CPUID register` drives the retry and does not
  decide the verdict, because J-Link emits it per access port while scanning
  and it does not on its own establish that the session never attached. As a
  reason to try again that costs one attempt; as a reason to call an operation
  failed it would report completed work as broken. Every captured failure
  prints it alongside `Could not connect to target.`, which both predicates
  match, so nothing is lost.

- **`lager install`'s deploy budget is now configurable, and the lock TTL
  follows it.** The deployment step was killed after a hardcoded 30 minutes,
  a literal in both the `subprocess.run` call and the message that reported
  it, with nothing reading an override. That budget covers the cold container
  build, which is the longest step by far -- roughly 14 minutes on ordinary
  box hardware, so the default was about a 2x margin. The margin disappears on
  anything slower: an emulated x86-64 guest, a low-power mini PC, a throttled
  VM, a cold apt cache. A healthy build then exceeded the limit and was cut off
  mid-build, after the previous container had already been removed, leaving the
  box with nothing running and the operator no way to retry with more time.

  `--timeout <seconds>` and `LAGER_INSTALL_TIMEOUT` now set it, flag winning
  over environment over the 1800-second default; `0` removes the bound
  entirely. A negative environment value falls back to the default rather than
  clamping to 0, because 0 means *unbounded* here -- clamping would turn a typo
  into an install with no deadline at all.

  The auto-lock TTL is derived from the resolved timeout rather than being a
  second literal sized against the first. It was 3600 precisely because the
  deploy timeout was 1800, and the comment said so; left fixed, a
  `--timeout 5400` install would have had its own lock reaped mid-deploy. It
  now tracks the budget and keeps 3600 as a floor. An unbounded deploy takes no
  TTL, since no finite one can outlast it.

  The timeout message now names the override, states that a re-run is safe and
  reuses whatever layers the interrupted build cached, and says the budget is
  not a verdict on the box -- the build may well have been progressing normally.

  The published documentation told operators to expect "up to 30 minutes",
  which was exactly the point at which the tool gave up. The documented
  expectation and the hard failure threshold are no longer the same number.

- **`lager python --detach` now returns as soon as the box has accepted the
  job, instead of after everything that makes a job slow to start.** Every step
  before the process was spawned ran inside the HTTP request: unpacking the
  module, `pip install -r requirements.txt` with no bound on it, the quiesce
  gate that can wait 69 seconds for a previous job's teardown, and the
  direct-USB handoff. A detached launch of a module carrying a
  `requirements.txt` therefore blocked the CLI on its 320-second read timeout
  before it could see the response saying the job had detached -- the one thing
  `-d` exists to avoid.

  The box now answers the client first and does all of that on one background
  thread. The job's registry entry -- `meta.json` and `output.log` -- is written
  before the response, so a `--reattach` issued immediately opens a file that
  exists rather than getting a 500, and `meta.json` gained a `starting` state to
  say so.

  **A failure to start is now reported through the job rather than to the
  launch.** A broken `requirements.txt` used to come back as an HTTP 422 the
  user saw at once, after the wait. It now happens after the response, so the
  pip transcript is written into the job's own log as stderr followed by an exit
  marker and `meta.json` reaches `failed` with return code 1 -- the same code
  the attached path reports for the same failure. `lager python --reattach <id>`
  shows the pip output and exits 1. That is a real loss of immediacy at launch
  time, and it is inherent: any wait long enough to catch a pip failure is the
  wait `-d` exists to avoid.

  Also fixed here: a detached run whose request carried no `LAGER_PROCESS_ID`
  registered itself under the literal directory `/tmp/lager_processes/None`. The
  box now mints an id and injects it into the child's environment, without which
  `--kill <id>` could never have found the job -- a job is located by reading
  `LAGER_PROCESS_ID` out of `/proc/*/environ`, not by its directory name.

- **`--timeout` now applies to `--detach`, without the box ceiling.** A detached
  job was never wrapped in `/usr/bin/timeout`, on the stated grounds that the
  wrapper would become the group leader `_signal_targets` reasons about. That is
  a true statement of fact but not a reason: `start_new_session` makes the
  wrapper a process-group leader whose child inherits its group, which is
  exactly the arrangement `_signal_targets` was written for and exactly what the
  attached path already does. A detached job is now wrapped whenever a deadline
  was actually asked for -- and only then, so the default `-d` path keeps the
  process tree it always had.

  `MAX_TIMEOUT` is deliberately not applied to it. That ceiling exists because
  the CLI's streaming read timeout is 320 seconds, and nothing streams a
  detached job; capping `-d --timeout 3600` to 300 would cut short exactly the
  long run `-d` exists for.

- **A detached run no longer holds the box lock forever.** The lock was acquired
  with `ttl_seconds: null` because the CLI's heartbeat thread dies with the CLI,
  and released by hand. That is workable while the job runs and a trap when it
  does not: a detached job that failed to start left the box locked with nothing
  running on it.

  The box now holds that lock for exactly as long as the job it launched --
  heartbeating while it runs, releasing when it ends however it ends. It can
  only ever touch the holder the CLI handed over, and only a lock the CLI
  freshly acquired is offered, so a `lager boxes lock` reservation the run
  merely resumed is never handed over and never released. The CLI arms the
  lapse TTL only once the box confirms it has taken over, so a newer CLI against
  a box too old to know about the handoff keeps today's eternal hold instead of
  letting the lock lapse under a running job.

- **The box's JSON responses now carry a `Content-Length`.** They were delimited
  by the socket closing, which worked only because nothing in `box/` sets
  `protocol_version` and `BaseHTTPRequestHandler` therefore defaults to
  HTTP/1.0 -- an invariant nothing stated and nothing tested, while
  `parse_multipart`'s own comment assumed the opposite. Streaming responses
  cannot carry a length and now say `Connection: close` instead of relying on
  that default. There is a test pinning `protocol_version`, because raising it
  to HTTP/1.1 would leave every streamed run waiting for a body end that never
  comes.

- **Four output-state checks in the supply and battery suites could never have
  passed.** `supply.sh` tests 3.3 and 3.5 and `battery.sh` tests 4.2 and 4.4
  matched the output of `lager supply|battery <net> state` against
  `disabled`, `output ... off` and `enabled: ... on`. The command reports
  channel state as `Channel <n>: OFF` / `Channel <n>: ON` and carries none of
  those words, so all four failed against a supply that was working correctly.
  They now match the shipped format, anchored on the channel field --
  `battery state` also prints a `Mode:` field carrying ON/OFF, and that must
  not be what decides the check.

  Found by running the suites for the first time. Fixed rather than
  baselined: a baseline of 4 here would have recorded "matches a format the
  CLI has never emitted" as the expected state.

## [0.41.0] - 2026-08-24

### Added

- **`lager update --version` and `lager install --version` accept a commit
  SHA.** A full 40-character SHA resolves to that exact commit; a release tag
  and a branch behave as before. Only the full 40 is accepted, because a short
  hex prefix cannot be told apart from a branch name.

  This exists because a branch is not a stable target. `--version main` is
  re-resolved against `origin/main` every time it is evaluated, so two
  invocations minutes apart can mean two different commits -- which is fine for
  "bring me up to date" and wrong for "is this box running the code I am
  testing". CI now pins both halves of a bench run to one commit and asks the
  second question properly.

  A commit has no pre-built image (only release tags are published), so a SHA
  target builds on the box, exactly as a branch does. The box must be able to
  reach the commit: it has to be on some branch or tag on the remote, and a
  commit that only ever existed in a pull-request ref, or that was force-pushed
  away, is refused with that reason rather than "not a tag or branch".

### Changed

- **The bench no longer runs on every push to `main`.** `Bench: Integration
  Tests` had a push trigger but no deploy step -- it only ever probed the box
  with `lager update --check`, and the one job that deploys is reached through
  the nightly chain or a dispatch. A push-triggered run could therefore only
  test whatever the previous night left on the box; the guard that catches this
  found it 1, 2, 3, 4 and 8 commits behind across a single afternoon, and
  correctly refused every one.

  Deploying on each push instead would cost roughly seven hours a day of a
  bench there is one of: a 48-minute suite against about nine pushes, all
  serialized, with merges queueing behind each other. So the bench runs
  nightly and on demand, and the trigger that could only produce refusals is
  gone. Bench-testing a specific commit is a `workflow_dispatch` after updating
  the box to it -- see `.github/workflows/README.md`.

- **Both bench jobs pin to the run's own commit instead of to `main`.** The
  lifecycle job deployed `main` unconditionally while the guard compared
  against `main` re-resolved at probe time, so any merge landing between the
  two made the box read as stale when it was running exactly the commit under
  test. Both now use `github.sha`, which is fixed for the life of a run, and in
  the nightly chain they share one run so the value cannot move between them.
  The N-1 -> current upgrade regression the lifecycle job exists for is
  unchanged; only its target is now named exactly.

- **The bench lifecycle's recovery step says when it leaves the bench without
  box software.** Recovery exists to turn a transient failure into "red run,
  healthy bench", and its `|| true` guards keep it from adding a second failure
  to an already-red run. But `|| true` alone also left it unable to report its
  own failure: when a broken sudoers file made `lager install` fail, recovery's
  reinstall failed the same way, the guard swallowed it, and the step reported
  success while the box had no container at all. The exit codes stay non-fatal;
  `lager hello` is now the verdict, and a bench that is still not answering
  raises an error annotation naming the command that fixes it.

### Fixed

- **`lager install` now completes on a box running `sudo-rs`.** Ubuntu switched
  the default `sudo` to `sudo-rs` in 25.10 and 26.04 LTS ships it as the
  default, and `sudo-rs` rejects wildcards in command arguments by design.
  Nineteen of the rules Lager wrote to `/etc/sudoers.d/lagerdata-udev` used
  one, so `visudo -c` failed and the install aborted at step 2 of 9, before
  anything was deployed -- on a configuration the documentation calls
  supported.

  Every rule now names its arguments exactly. The staged rule and modprobe
  files are granted by filename rather than by `/tmp/*.rules`, which is also a
  narrower grant: the glob matched any file an attacker could stage in a
  world-writable directory. The mode and owner wildcards are replaced by the
  values actually applied, which made the list *shorter* -- the `chown -R`
  call sites pass three arguments and so never matched a two-argument
  `chown * /etc/lager` rule in the first place, and `chown` on
  `/etc/lager/version` has no call site at all. The login user's gid, the one
  genuinely dynamic value, is resolved on the box. The firewall script's
  trailing wildcard is replaced by the exact invocation, since its only
  argument form (`--corporate-vpn <iface>`) is known when the file is written.

  Two things found while fixing it. The file was installed *before*
  `visudo -c` ran, so a validation failure left the box with a broken
  `/etc/sudoers.d` -- worse than not having tried. It is now staged, validated
  with `visudo -c -f`, and installed only on success. And the manual-fix text
  `lager box config apply` prints on a box missing the grant taught the same
  globbed rules, handing an operator a file their own `visudo` would reject on
  exactly the release where they were most likely to need it.

  A contract test pins every rule as wildcard-free, and pins that the literal
  grants still match the commands the CLI actually runs -- byte-for-byte, since
  sudo compares the command line verbatim and a trailing-slash difference is a
  silent "a password is required". That test is the only thing that can catch
  this class of bug: every box we can reach carries a blanket
  `(ALL) NOPASSWD: ALL`, so the narrow grants are never exercised on hardware
  and a broken one is invisible to a green bench run.

- **`DEBIAN_FRONTEND` and `NEEDRESTART_SUSPEND` now reach `apt` during
  install.** They were passed as `sudo VAR=value apt-get ...`, and sudo's
  default `env_reset` discards assignments made on its own command line unless
  the authorising sudoers rule carries `SETENV`. During install no Lager
  sudoers file exists yet -- apt runs under the operator's own rights -- so
  both variables were dropped without a word, and `needrestart` ran during
  installation, which is precisely what setting them was meant to prevent. Its
  service-restart scan appearing in the log is the proof they never arrived.

  The nine install-path invocations now use `sudo env VAR=value apt-get ...`,
  which runs `env` as root and lets it set the variables, so nothing depends on
  sudoers policy.

  Deliberately **not** applied to the two call sites that run on a provisioned
  box (`lager update`'s venv prerequisite and `lager box config apply`'s
  package install). Those rely on `NOPASSWD: SETENV: /usr/bin/apt-get`, which
  authorises *apt-get*; under `sudo env` the command run as root is
  `/usr/bin/env`, the rule stops matching, and `sudo -n` is refused. Keeping
  `sudo VAR=` there is also the narrower grant, since permitting `/usr/bin/env`
  would permit every binary. Both halves are pinned by tests, because applying
  either shape uniformly silently breaks the other's call sites.



- **`lager --box ""` no longer silently runs against your default box.** An
  empty string is falsy, so an explicitly empty `--box` fell into the "no box
  given" branch and resolved to whatever the default was -- the caller named
  one box and got another, with nothing in the output saying so. It is now
  refused, matching `lager boxes add --name ""`, which already rejected an
  empty name. Both box resolvers are guarded: they duplicate the resolution
  logic rather than one delegating to the other, so a guard in only one would
  have left the other's callers still defaulting. Omitting `--box` is
  unchanged and still uses the default box.

## [0.40.0] - 2026-08-21

### Added

- **A Getting Started guide covering box setup end to end.** Nine new
  pages under `docs/source/getting-started/`, including setting up a Lager
  Box, adding a first box, instruments, nets, a first test, a glossary and
  troubleshooting -- and the sudo-rs behavior an operator hits on Ubuntu
  25.10 and newer.

- **`lager install` now uses the pre-built box image for a release tag, taking a
  fresh install from about 14 minutes to about 2.** Building the box image is by
  far the slowest part of an install, and an install always pays the full cold
  cost: the deployment prunes the builder cache before it starts, so there is
  never a warm layer cache to reuse. `lager update --pull` already avoided that
  build for release tags; install was the one path that could not.

  On by default here, unlike `lager update`. The reason update's pull stays
  opt-in -- it loses to a warm layer cache on a code-only update -- cannot apply
  to an install, whose cache is always cold. `--no-pull` forces a local build,
  and `LAGER_BOX_IMAGE_PULL=0` does the same for a whole shell.

  Only release tags publish an image, so `--version main` and other branch
  targets still build on the box and now say so, with the time a release tag
  would have cost instead.

  The image is verified the same way `lager update` verifies it: resolved to an
  immutable digest and pulled by digest rather than by tag, pulled anonymously
  through a throwaway docker config so a box's unrelated registry credentials
  cannot deny it, pinned to the box's architecture, and required to carry an
  `org.opencontainers.image.version` label naming the exact tag requested. An
  unlabelled or mismatched image is discarded rather than trusted. Every miss
  falls back to the local build -- a slow install that works beats a fast one
  that does not. The digest that was used is recorded in
  `/etc/lager/image-source`, which `lager install` previously did not write at
  all.

  The decision about which versions have a published image is made in the same
  conditional that already resolves a semver pin to a release tag, so "what has
  an image" cannot drift from "what has a tag". A test pins that agreement
  against the client's own answer.

### Changed

- **ShellCheck now covers the same files as the `bash -n` syntax check.** The
  two steps had drifted to different scopes, and the gap held the shell with
  the most to get wrong: the 1600-line box provisioning script, the firewall
  script and the box start scripts all run as root, and none of them were
  linted. All eleven newly covered files pass at the existing severity with no
  new exclusions.

- **The box's MCP server is ported to MCP Python SDK v2, and the `mcp`
  dependency is uncapped.** v0.33.1 pinned `mcp` below 2.0 in both the box
  image and the CLI's optional `mcp` extra, because SDK 2.0 renamed `FastMCP`
  to `MCPServer` and moved transport configuration (`host`, `port`,
  `transport_security`) off `mcp.settings` onto `run()` /
  `streamable_http_app()`. `box/lager/mcp/server.py` now uses the 2.x API and
  both constraints move to `>=2.0.0,<3` -- a floor, not just a wider ceiling,
  since the server can no longer import under 1.x. Boxes pick this up on the
  next `lager update`.

  Two behaviors worth knowing about, neither visible in the tool surface:

  - SDK 2.0 removed the ambient `mcp.get_context()`, so the per-request
    context is now injected as a tool parameter and handed down explicitly.
    `discover_bench` and `discover_dut` still echo the address you connected
    on into their `lager python ... --box <addr>` hint; that address is read
    from the request `Host` header, falling back to the socket peer, exactly
    as before.
  - DNS-rebinding protection now auto-arms inside `streamable_http_app()`
    unless transport security is passed explicitly. The server passes it, so
    a box reached at its LAN address keeps answering rather than returning
    `421 Invalid Host header`.

  The MCP endpoint is unchanged: `http://<box-ip>:8100/mcp`.

- **`mcp` is now a direct test requirement instead of arriving under
  `fastmcp`.** Nothing in the tree imports `fastmcp`; it was listed only as a
  way to pull the SDK in, and its own dependency chain capped `mcp` below 2.0
  -- which silently decided which SDK major every unit suite ran against, and
  would have made the test requirements unresolvable against the widened
  extra. `test/requirements-unit.txt` names `mcp` itself.

### Fixed

- **The deploy script's ssh wrapper no longer leaves a temp file behind on
  Ctrl-C, and no longer fails a deploy over one it cannot create.** `ssh_t`
  captures ssh's own stderr so it can filter it in order, and it allocated
  that capture file per call -- which put two new ways to fail on a path that
  runs a dozen times per deploy. The `rm -f` sat after the ssh call, so an
  interrupt of a script that runs for half an hour skipped it and left the
  file in `TMPDIR` for good. And a `TMPDIR` that could not be written aborted
  the deploy at the assignment under `set -e`, before ssh ran, leaving
  `mktemp`'s own message and nothing else. There is now one capture file per
  run, created where the failure can be explained and removed by the exit
  trap, which does cover Ctrl-C. The filter also reads it as text: a single
  NUL byte in the stream made `grep` call the file binary and print
  `Binary file ... matches` in place of the error line the operator needed.

- **A failed Docker install no longer points at a line that may not be there.**
  The step named the failing command unconditionally, but the ssh session can
  fail on its own -- a connect timeout, a rejected host key, a dropped
  multiplexed connection -- and two links of the chain are deliberately
  unwrapped because a failure there is not fatal. In any of those cases no
  `[lager] STEP FAILED` line is printed, and the operator was sent looking for
  one. The wording is now conditional and says what it means if the line is
  absent.

- **The boot-enable check tells "could not reach the box" apart from "the unit
  is disabled".** `systemctl is-enabled` answers 0 for enabled and 1 for
  disabled or masked, while ssh answers 255 when it never reached the box at
  all. Folding those together stated a fact about the unit from an exit code
  that never got near it.

- **A failed Docker install step now names the command that failed.** The step
  ran eight commands as one `&&` chain behind a single
  `[ERROR] Failed to install Docker`; four of them print nothing on success, so
  a failure in any of those left a transcript that simply stopped, with no
  command named and nothing to act on. Each link now reports its own label and
  exit status, the failure message points at that line, and it offers
  `systemctl status docker` / `journalctl -xeu docker.service` when the
  packages landed and the daemon is the likely cause.

- **`ssh_t` no longer prints ssh's own errors out of order.** The
  "connection closed" filter ran in a process substitution, which bash does not
  wait for, so a real diagnostic ("Permission denied", "Connection refused")
  could land after the caller had already printed its generic failure -- 26 of
  200 runs against a stub ssh that fails immediately, 0 of 200 after. The
  filter now runs over captured output, in order.

- **The printed manual-recovery commands are equivalent to the step they
  replace again.** `systemctl enable docker` was missing from them, and a
  re-run skips the whole install block once `command -v docker` succeeds, so a
  box recovered by hand worked until its next reboot and then came up with no
  docker daemon. The `enable` in the container step also announced success
  whether or not it worked; it now checks `systemctl is-enabled` and warns when
  the unit is not enabled. `systemctl enable docker` is granted on both
  `/bin` and `/usr/bin` in the generated sudoers, matching `restart` and
  `reset-failed`.

- **A deliberate `ctx.exit()` is no longer reported as a crash, and no longer
  has its exit code rewritten to 1.** `click.exceptions.Exit` subclasses
  `RuntimeError`, so a broad `except Exception` caught every intentional exit
  raised inside its own `try` block: the command printed a Python traceback for
  a designed exit, rendered the exception payload as the message (`Error: 2`),
  and then exited 1.

  The visible case was `lager update --check` against a box whose SSH key is not
  set up. That path asks for 2 -- "the probe could not run" -- and delivered 1,
  which in `--check`'s vocabulary means "an update is available": a claim the
  command was in no position to make, having never reached the box. Anything
  branching on the code got the wrong answer, and
  `integration-tests.yml`'s `rc -gt 1` branch was unreachable.

  It was not one call site. Eleven `try` blocks across seven files had the same
  shape, and two were doing visible damage of their own:
  `lager binaries remove <nonexistent>` printed "binary not found", had its
  `ctx.exit(1)` cancelled outright by an `except Exception: pass`, and continued
  on into the removal; `lager uart` treated the `ctx.exit()` that ends a session
  as a connection error, retried the whole session, and rewrote the session's
  exit code to 1 -- worked around until now by comparing `str(last_error) != "0"`
  against `str(Exit(0))`, which is now deleted. All eleven re-raise `Exit` and
  `Abort` ahead of the broad handler, as `cli/commands/box/ssh.py` already did.

  `tools/check_control_flow_handlers.py` runs in the `static-checks` gate to keep
  the shape from coming back. It is ordering-aware -- a handler placed after
  `except Exception` never runs -- and its own detection cases are tested, since
  a gate that cannot fail is not a gate.

  `lager update`'s traceback is now printed only under `--verbose`, and to
  stderr rather than stdout, where it had been corrupting piped output.

- **A CI job is no longer refused by its own box lock.** Auto-lock acquires with
  `get_lock_holder()`, which under CI is a per-process identity ending in the
  pid, but the pre-command check compared the stored holder against
  `get_lager_user()`. Those two strings can never be equal in CI, so every
  command after the first was refused by the lock the first one had just taken,
  and the error named the running job as the culprit. It was invisible on a
  developer machine, where `get_lock_holder()` falls back to `get_lager_user()`
  and both sides of the comparison are the same string.

  The check now compares lock *scope* -- the holder with its per-process pid
  removed -- so consecutive commands in one job match, while two jobs of one
  run, and two runs of one workflow, stay distinct as before. It still accepts a
  plain user, because `lager boxes lock` and the bash test harness record one;
  fixing only the CI identity would have broken those. `LAGER_LOCK_HOLDER` now
  works end to end, having previously been unable to satisfy the comparison at
  all.

  The same comparison appears four times on the lock path, and all four now
  compare scope: the pre-command check, the pre-acquire probe, the
  `previous_user` classification after an acquire, and the conflict branch that
  decides whether to wait. Fixing only the first would have been worse than the
  original bug -- the command would stop being refused and instead block on the
  wait loop for `LAGER_LOCK_WAIT`, 1800s under CI, on a lock it already held.

- **The host CLI installs to `~/.lager_venv`, because `~/.lager/venv` could
  never work.** `~/.lager` is the CLI's own global config file and box registry
  (`config.DEFAULT_CONFIG_FILE_NAME`, and the path `box_storage` reads). The
  host-CLI feature shipped in v0.32.6 put its venv *inside* that same name, so
  the two collided -- one wanting a file, the other a directory -- and whichever
  was created first made the other impossible:

  - Config file first: `python3 -m venv "$HOME/.lager/venv"` fails with
    `[Errno 20] Not a directory`, permanently. Every update reported
    `venv creation failed (is the python3-venv package installed?)` on hosts
    where that package was installed and working -- the message named a cause
    nothing had checked.
  - Host CLI first: the venv works, and the CLI on that host can no longer read
    or write its config or box registry (`IsADirectoryError`). That is worse
    than not installing it, because the CLI runs but cannot keep state -- and
    the whole point of the feature is that someone SSH-ing in gets a working,
    version-matched CLI.

  Measured across the fleet: every box was in one state or the other, so the
  feature had not worked anywhere since it shipped. `~/.lager_venv` follows the
  convention the rest of the host-side state already uses
  (`~/.lager_update_check`, `~/.lager_gateway_auth`).

  Boxes carrying the old venv are migrated on their next install or update: the
  stale `~/.lager/venv` is removed and `~/.lager` is retired with `rmdir` --
  guarded on the path being a directory, and `rmdir` rather than a recursive
  delete, so it is inert wherever `~/.lager` is the config file and cannot take
  anything else with it.

  The exit-42 message now points at the command's own error instead of guessing,
  and that error is printed whether or not `--verbose` is set. A failed host-CLI
  step is also repeated in the end-of-run summary, next to
  `<box> updated to version ...`; previously the only mention was one yellow
  line inside a 19-step progress render that then printed `Complete!`, so a box
  looked fully updated while a shipped feature was silently absent.

  Two pieces of drift surfaced while pinning the two implementations together:
  `setup_and_deploy_box.sh` created the `~/.local/bin/lager-mcp` symlink that
  `_host_cli` deliberately removes, and its exit-41 text had diverged from the
  module's. The drift guard now compares each exit-code message exactly rather
  than by substring, which is what let them diverge unnoticed.

- **A command that dispatches to a missing helper script now says so, instead of
  raising a `ValueError` traceback that looks like a box problem.**
  `get_impl_path()` searched `cli/impl/{power,measurement,communication,device}/`
  with `os.path.exists`, then fell through to the root `impl/` directory and
  returned that path **without checking it existed**. A caller asking for a
  script that is not in the tree received a well-formed path to a file that is
  not there.

  Nothing failed at that point. The dead path travelled on to
  `run_python_internal`, which raised a bare
  `ValueError: Could not find runnable ...` -- and by then the box had been
  resolved and the net validated over the network, so the traceback read as a
  box or connectivity fault rather than a missing file. Sixteen `lager logic`
  subcommands (`measure`, `trigger` and `cursor`, dispatching to
  `measurement.py`, `trigger.py` and `cursor.py`) had been failing exactly that
  way, with nothing pointing at the reason.

  `get_impl_path()` now checks the root fallback like every other candidate and
  raises a `LagerError` naming the script, with the searched directories under
  `--debug`. The root fallback still resolves -- `cli/impl/box_config.py` lives
  there -- so this is a missing check, not a removed code path.

  `test/unit/cli/test_impl_script_dispatch.py` walks every `run_backend` and
  `get_impl_path` call site in `cli/` and asserts each script name resolves.
  Nothing could see this before: the scripts are read off disk and uploaded to
  the box rather than imported, so no import test, linter or type checker
  resolves the filename strings that couple a command to its implementation.
  The three scripts `lager logic` needs are recorded in a two-sided
  `KNOWN_MISSING` baseline (#261) -- a new unresolvable dispatch fails, and so
  does a listed name that starts resolving, so the baseline can only shrink.
- **A Rigol MSO5204's logic channel can now have a net.** `lager instruments`
  advertised `logic: 1` on the scope, but `lager nets add <name> logic ...` was
  refused: the instrument's role list said `scope` only, while its channel map
  listed both. `lager nets add` is the only gate on role -- the box stores what
  it is given -- so the CLI's narrower copy made `lager logic` unusable on the
  one instrument in the fleet that does logic capture.

  The roles are written down three times (the box's `SUPPORTED_USB` and
  `CHANNEL_MAPS`, and the CLI's `INSTRUMENT_NET_MAP`), which `nets.py` already
  flagged as duplication. This was the only instrument where they disagreed;
  `test_instrument_role_tables.py` now asserts all three agree for every
  instrument, so the next omission fails a gate instead of quietly removing a
  capability.

- **`lager python --timeout` now stops the script.** The option was never being
  dropped -- it reached the box and was applied as `/usr/bin/timeout N` -- but
  GNU `timeout` sends SIGTERM at the deadline and nothing more. A script that
  does not return from SIGTERM therefore did not stop: one blocked in an
  uninterruptible call (a pyvisa, libusb or serial read, which is the normal
  case on a box) or one that installs its own handler. `--timeout 3` against a
  30-second script was measured still running 17 minutes later, ended by a CI
  step timeout rather than by the timeout it was given.

  The wrapper now carries `--kill-after`, so the deadline escalates to SIGKILL
  after `CLEANUP_GRACE_S` -- the same escalation `_signal_and_reap` already
  applied wherever else a job is stopped. Verified on a box: a script that
  installs a SIGTERM handler and sleeps 30 seconds now returns in 9 with
  `--timeout 3`, and one that honours SIGTERM still exits 124 at its deadline,
  unchanged.

- **A script killed by its timeout reports 137 instead of 247.** Fixing the
  above exposed a second defect immediately behind it. GNU `timeout` puts itself
  in its child's process group, so the SIGKILL it sends at the end of the grace
  window kills the wrapper too; the box reports Python's `Popen.wait()` value,
  which is `-9` for a signal death rather than the 137 a shell would show. The
  CLI passed that straight to `sys.exit`, so the caller saw 247 (256-9) and no
  explanation -- and `SIGKILL_EXIT_CODE = 137` matched nothing, leaving
  "Script forcibly killed due to timeout." unreachable, as it had been for the
  whole life of the feature.

  Box-reported codes are now mapped onto the 128+N convention those constants
  are written in. `-1` is passed through: it is `FAILED_TO_RETRIEVE_EXIT_CODE`,
  and also what `terminate_process` returns when it had to kill something, and
  also SIGHUP death -- already indistinguishable on the wire, and mapping it
  would invent a signal nobody sent.

- **`--timeout` above the box's ceiling says so instead of quietly running
  shorter.** Values over `MAX_TIMEOUT` were reduced by a bare `min()`, so a job
  asking for 600 seconds ran 300 with nothing said -- which reads as the timeout
  firing early rather than as a ceiling being applied. The ceiling is unchanged
  and now logged. `--timeout` is also a no-op with `--detach`, now stated in
  `--help` and logged rather than left to be discovered.

  A regression test pins the box ceiling below the CLI's HTTP read timeout. The
  two sit either side of the wheel boundary with 15 seconds between them, and a
  deadline the client stops waiting for reports a connection error rather than a
  timeout.

- **The sixteen `lager logic measure` / `trigger` / `cursor` subcommands work
  again.** They dispatched to `measurement.py`, `trigger.py` and `cursor.py`,
  which had been consolidated into `scope.py` -- the actions themselves never
  moved, and `scope.py` has handled all three families for PicoScope and Rigol
  the whole time. Only the three helpers in `logic.py` were left naming the old
  files, so every one of these subcommands failed after resolving a box and
  validating a net over the network, which made a local dispatch fault read as a
  box or connectivity problem.

  Two of them were wrong in a second way: `measure pw-pos` and `measure pw-neg`
  sent `measure_pw_pos`/`measure_pw_neg`, but `scope.py` registers those actions
  as `measure_pulse_width_pos`/`measure_pulse_width_neg` -- the names
  `lager scope` has always sent. Repointing the file alone would have left these
  two broken, in a way a file-existence check cannot see.

  `test_logic_dispatch_actions.py` now asserts the real contract: every action a
  command sends is one the script it targets actually handles. The previous
  check was that the script *file* existed, which the pulse-width pair satisfied
  while still being undeliverable.
