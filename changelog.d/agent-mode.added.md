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
