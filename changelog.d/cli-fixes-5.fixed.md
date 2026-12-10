- **`lager python` no longer hangs when a script sends a large object with
  `lager.output()`.** The box sends an object larger than about 1 KB in
  several stream frames, and the CLI looped on the partial object at full CPU.
  It now waits for the rest of the object.
- **`lager uart --sessions` reports an error when it cannot read the box's
  reply.** An error status or a reply that is not a session list printed
  "No UART sessions are active" and exited 0. It now exits 1, and JSON mode
  writes the error envelope instead of an empty session list.
- **`lager python --continue`, `lager python --console` and `lager router
  add-net` report a box reply that is not a JSON object as an error.** An
  HTML page or a JSON array in the reply ended these commands with a Python
  traceback.
- **`lager adc`, `thermocouple`, `dac`, `watt` and the `lager eload` mode
  commands report a missing reading as an error.** The box sends a NaN or
  infinite reading as null, and these commands ended with a Python traceback.
  They now exit 1 with an error that names the quantity and the net.
- **A net name with `#` or `?` no longer changes or deletes a different
  net.** `lager router add-net`, `lager nets delete`, `lager nets
  set-power-up` and the Net Manager sent the name in the URL unquoted. The box
  read only the part before the `#` or `?`, so it could delete the net with
  that shorter name.
- **`lager python --label` refuses a label key that ends in a newline.** The
  box dropped such a label from the run record without a message. The CLI now
  refuses it as a usage error.
