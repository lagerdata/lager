- **`lager dac` value errors exit 2.** A value out of range or not a number
  exits 2 (`usage`) with the error envelope in JSON mode, before the box is
  contacted. A negative value, such as `lager dac dac1 -0.5`, is read as the
  voltage instead of an unknown option.

- **A net command fails fast when the box does not accept a connection.** It
  exits 4 at the lock request, with `lager hello` as the fix, instead of
  also waiting on the net list and its own request. The error envelope for an
  unreachable box or a missing net now lists a command to run next.
