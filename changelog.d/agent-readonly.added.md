- **`LAGER_READ_ONLY=1` runs only the commands that read.** Any other command,
  including `lager python`, exits 10 (`read_only`) before it does anything, so
  an AI agent session cannot change the bench. `lager supply <net> voltage`
  with no value still reads, and `lager uart` is refused only with `--send`,
  `--interactive`, or `--force`.
