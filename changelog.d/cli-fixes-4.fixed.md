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
