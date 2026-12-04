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
