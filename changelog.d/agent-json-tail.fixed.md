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
