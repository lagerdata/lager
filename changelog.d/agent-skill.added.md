- **`lager agent` gives an AI coding agent a guide to the CLI.**
  `lager agent install` writes a skill for Claude Code. `--target codex` writes
  a block in `AGENTS.md`, and `--target cursor` writes a Cursor rule. The guide
  tells the agent to name the box, use JSON, and set a time limit on each
  stream. It also gives the safety class of each command, and tells the agent
  to ask a human before it changes the bench. `lager agent guide` prints the
  guide for any agent. The guide is part of the CLI, so it agrees with the
  installed version. A file that you edited is kept unless you use `--force`.
