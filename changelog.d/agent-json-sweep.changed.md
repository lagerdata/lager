- **A command that only reads no longer takes the box lock.** `lager adc NET`,
  `lager supply NET voltage` with no value, `lager usb NET state` and the other
  reads examine the lock and stop with exit code 6 when another holder has the
  box, but do not take it. So a read does not show the box as in use to other
  users. A command that can change the bench takes the lock as before.
  `ble-sniffer capture`, `scan` and `rssi` also take it, because they keep the
  sniffer in use for a long time.
