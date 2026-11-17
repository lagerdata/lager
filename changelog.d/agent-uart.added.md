- **`lager uart` can stop on its own.** `--duration`, `--until REGEX`, and
  `--max-bytes` end a read, so a script or an AI agent gets its prompt back.
  `--send TEXT` writes one line before the read. When `--until` finds no match
  in the `--duration` time, the command exits 5. `lager debug <net> gdbserver
  --rtt --duration S` stops the RTT stream after S seconds.
