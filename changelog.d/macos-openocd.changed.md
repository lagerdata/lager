- **On a Mac Box, a debug probe's GDB server accepts connections from that Mac
  only.** J-Link and OpenOCD GDB servers there listen on 127.0.0.1, as the host
  agent does, instead of on every interface; run `gdb` on the Mac. A Box installed
  on another Mac with `lager install --ip` is unchanged, and so is a Linux Box.
