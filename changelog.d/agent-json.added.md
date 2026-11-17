- **More commands print JSON with `--json`.** `lager hello`, `lager boxes`,
  `lager instruments`, `lager nets`, `lager supply <net> state`,
  `lager battery <net> state`, `lager debug <net> status`, and
  `lager defaults` now take `--json`. `lager nets --json` includes the
  metadata of each net, such as `purpose`, `dut_connection`, and
  `test_hints`. Every existing `--json` flag also follows `--output json` and
  `LAGER_OUTPUT`. The global mode never approves `lager debug erase`.
