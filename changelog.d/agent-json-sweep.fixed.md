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
