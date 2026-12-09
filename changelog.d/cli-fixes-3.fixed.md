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
