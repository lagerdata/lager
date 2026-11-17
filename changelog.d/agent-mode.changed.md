- **Exit codes now tell you why a command failed.** A missing box or net exits
  3, an unreachable box 4, a timeout 5, and a box locked by someone else 6. A
  usage error or no selected box exits 2. Before, all of these exited 1.
  Scripts that test for exit code 1 must accept the new codes. The table is in
  the CLI overview.

- **A declined confirmation now exits 7, not 0.** This applies to `lager
  supply`, `lager battery`, `lager arm`, and `lager debug erase` and `memrd`.
  A confirmation that gets no answer because stdin closed now exits 8, not 1.

- **`lager` with no command and no terminal shows help.** Before, it started
  the interactive terminal, which waits for input that a script never sends.
