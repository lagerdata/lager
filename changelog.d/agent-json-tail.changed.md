- **`--json` output that was a JSON array is one JSON object.**
  `lager hsm NET objects --json` prints `{"netname", "objects": [...]}`,
  `lager drivers list --json` prints `{"drivers": [...]}`,
  `lager nets state --json` prints `{"nets": [...]}`, each
  `lager box-config <group> list --json` prints an object named for its field
  (for example `{"pip_packages": [...]}`), and `lager box-config audit --json`
  prints `{"entries": [...]}`. Read the list from that field.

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
