- **`lager install --ip <mac> --firewall-allow <CIDR>` puts a pf firewall in
  front of the Box's ports.** Ports 9000, 8301, 8100, 8765 and 8085 then
  accept connections only from that Mac, Docker Desktop's VM network and the
  listed networks. A launchd job loads the rules again at every boot, and
  `lager uninstall` removes both. Without the option, nothing changes: the
  ports stay open to that Mac's network, with a warning.
- **`lager update` keeps the firewall state of a Box on a remote Mac.** It
  loads the existing pf anchor again and adds none.
  `lager update --firewall-allow <CIDR>` writes the anchor with the given
  networks. On a Linux Box, `--firewall-allow` is a usage error.
- **On a Mac, a Box at a loopback address is this Mac's Box only when a Box
  is installed on this Mac.** Any Box saved at `127.0.0.1`, `localhost` or
  `::1` counted, including one reached through a port forward. With no local
  install, `lager install`, `lager update`, `lager uninstall`, `lager ssh` and
  other commands that use SSH now stop with an error for such a Box.
