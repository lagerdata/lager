- **`lager ble-sniffer <net> scan` lists the devices that advertise.** The sniffer listens for
  `--duration` seconds (default 5) and writes no pcap. The command prints one row per device:
  address, address type, name, mean RSSI, the advertising PDU types, and the decoded
  advertising data (flags, TX power, appearance, service UUIDs, service data and manufacturer
  IDs). `--json` adds the raw payloads. A script uses
  `Net.get(name, type=NetType.BleSniffer).scan()`.
- **`lager ble-sniffer <net> rssi` measures the RSSI of each advertising device.** It prints
  packets, mean, minimum and maximum RSSI in dBm for each device, and the mean on channels 37,
  38 and 39. `--address` limits either command to one device, and `--channel` to one or two of
  the advertising channels. A script uses `.rssi()`. The Lager Box must run this version too
  for both commands.
