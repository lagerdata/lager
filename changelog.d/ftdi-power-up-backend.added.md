- **FTDI gpio nets can declare the level they power up at.** `lager nets
  set-power-up` and `nets add --power-up` now accept FT232H, FT2232H and
  FT4232H nets on pins AD0-AD7. The part stores nothing, so `lager nets
  apply-power-up` keeps the levels on the box and drives them now. After a
  power cycle, the box drives each declared level, not the last `lager gpo`
  level, as soon as the part is back on USB, and `apply-power-up --check`
  fails if the box is not watching for it. Until then the pins read HIGH, so
  fit a pull-down to any line that switches a load.
