- **The `LAGER_READ_ONLY` refusal names one fix: ask a human.** Its error
  envelope also listed "unset LAGER_READ_ONLY", which an agent can read as a
  next step. Turning read-only mode off is the human's decision.

- **`lager agent guide` prints the guide as text in JSON mode.** With
  `LAGER_OUTPUT=json`, which the guide itself tells agents to set, it printed
  the whole document as one JSON string. `--list` still prints JSON.

- **A missing instrument exits 3 (`not_found`).** When the box reports that a
  net's instrument is not on USB or does not answer (for example
  `LJME_DEVICE_NOT_FOUND`), the command exits 3 with `lager instruments` and
  `lager nets` as fixes, instead of 1 with no fixes.

- **A box that does not accept a connection exits 4 (`unreachable`)
  everywhere.** `lager hello` and other commands gave 5 (`timeout`) for a
  connect timeout, which net commands report as 4. A box that accepts the
  connection and then does not answer still exits 5.

- **A command's own `--json` keeps stdout for the JSON object when it asks
  for confirmation.** The question and a "no" go to stderr; with stdin piped,
  the question is a JSON warning line and the answer is read from stdin.
  `lager nets apply-power-up` asks through the same confirmation as other
  commands, so "no" exits 7.
