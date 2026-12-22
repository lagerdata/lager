# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
hardware_service adapter for an ID net kept in a file on a USB stick.

The stick is found by its USB VID:PID, plus its serial number when the net
gives one. The file is ``LAGERID.TXT`` at the top of the stick.

* Linux Box: the Box server cannot mount, so the stick's FAT16/FAT32 file
  system is read and written directly through its partition's device node
  (``lager.util.fat``). A udev rule from ``lager box-config udev add
  VID:PID --block`` lets the server open that node; nothing else on the
  host is opened. The stick must not be mounted on the host meanwhile.
* Mac Box: this runs in the host agent, where macOS has mounted the stick
  under /Volumes; the file is read and written there.

``write_id_file`` is the one call that changes the stick;
``lager.safety.invoke_action`` maps it to the bench policy's ``flash``
action.
"""
from __future__ import annotations

import glob
import os
import plistlib
import subprocess
import sys
from typing import List, Optional

FILE_NAME = 'LAGERID.TXT'
_SYS_BLOCK = '/sys/block'
_DEV = '/dev'


class StickError(Exception):
    """The stick or its file could not be reached; ``code`` as in lager.util.fat."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _norm(value) -> str:
    text = str(value or '').strip().lower()
    return text[2:] if text.startswith('0x') else text


def _describe(vid, pid, serial) -> str:
    return 'USB stick %s:%s%s' % (vid, pid, ' (serial %s)' % serial if serial else '')


# --------------------------------------------------------------------------- #
# Linux                                                                        #
# --------------------------------------------------------------------------- #

def _read_attr(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def _usb_device_dir(block_dir: str) -> Optional[str]:
    """The USB device directory above a /sys/block/sdX, or None."""
    here = os.path.realpath(os.path.join(block_dir, 'device'))
    while here and here != '/':
        if os.path.exists(os.path.join(here, 'idVendor')):
            return here
        here = os.path.dirname(here)
    return None


def linux_sticks(vid: str, pid: str, sys_block: str = _SYS_BLOCK) -> List[dict]:
    """Every block device whose USB device is vid:pid: ``{disk, serial, ro, parts}``."""
    found = []
    for block_dir in sorted(glob.glob(os.path.join(sys_block, 'sd*'))):
        usb = _usb_device_dir(block_dir)
        if usb is None:
            continue
        if (_norm(_read_attr(os.path.join(usb, 'idVendor'))) != vid
                or _norm(_read_attr(os.path.join(usb, 'idProduct'))) != pid):
            continue
        disk = os.path.basename(block_dir)
        parts = sorted(os.path.basename(p) for p in glob.glob(os.path.join(block_dir, disk + '*'))
                       if os.path.isdir(p))
        found.append({'disk': disk, 'serial': _read_attr(os.path.join(usb, 'serial')),
                      'ro': _read_attr(os.path.join(block_dir, 'ro')) == '1',
                      'parts': parts})
    return found


def _mounted(nodes: List[str]) -> List[str]:
    """Which of *nodes* this process can see mounted (best effort)."""
    try:
        with open('/proc/mounts') as f:
            sources = {line.split()[0] for line in f if line.strip()}
    except OSError:
        return []
    return [n for n in nodes if n in sources]


def _linux_volume_path(vid, pid, serial, *, writing: bool) -> str:
    sticks = linux_sticks(vid, pid, sys_block=_SYS_BLOCK)
    if serial:
        sticks = [s for s in sticks if s['serial'] == serial]
    where = _describe(vid, pid, serial)
    if not sticks:
        raise StickError('unreadable', 'the %s is not plugged into this Box' % where)
    if len(sticks) > 1:
        serials = ', '.join(sorted(s['serial'] or '(none)' for s in sticks))
        raise StickError('invalid', 'this Box has %d USB sticks %s:%s (serials %s); '
                         'give the ID net the serial of its own' % (len(sticks), vid, pid,
                                                                    serials))
    stick = sticks[0]
    if writing and stick['ro']:
        raise StickError('unreadable', 'the %s is write-protected' % where)
    node = os.path.join(_DEV, stick['parts'][0] if stick['parts'] else stick['disk'])
    if writing:
        busy = _mounted([os.path.join(_DEV, p) for p in [stick['disk']] + stick['parts']])
        if busy:
            raise StickError('unreadable', 'the %s is mounted (%s); unmount it on the Box '
                             'before Lager writes to it' % (where, ', '.join(busy)))
    return node


def _linux_open(node: str, vid: str, pid: str, writable: bool):
    from lager.util import fat
    try:
        return fat.FileVolume(node, writable=writable)
    except fat.FatError as exc:
        if 'ermission' in exc.message:
            raise StickError('unreadable', 'the Box may not open the USB stick %s:%s yet. '
                             'Run `lager box-config udev add %s:%s --block` and then '
                             '`lager box-config apply`' % (vid, pid, vid, pid))
        raise StickError(exc.code, exc.message)


# --------------------------------------------------------------------------- #
# macOS                                                                        #
# --------------------------------------------------------------------------- #

def _bsd_names(node: dict) -> List[str]:
    """Partition BSD names (disk4s1) below an ioreg node, depth first."""
    names = []
    for child in node.get('IORegistryEntryChildren', []) or []:
        name = child.get('BSD Name')
        if name and child.get('Whole') is False:
            names.append(name)
        names += _bsd_names(child)
    return names


def mac_sticks(vid: str, pid: str, ioreg_plist: bytes) -> List[dict]:
    """Every USB device vid:pid in ``ioreg -r -c IOUSBHostDevice -l -a`` output."""
    found = []
    for dev in plistlib.loads(ioreg_plist) or []:
        if ('%04x' % int(dev.get('idVendor', -1) & 0xFFFF) != vid
                or '%04x' % int(dev.get('idProduct', -1) & 0xFFFF) != pid):
            continue
        found.append({'serial': str(dev.get('USB Serial Number') or ''),
                      'partitions': _bsd_names(dev)})
    return found


def _mac_mount_point(vid, pid, serial) -> str:
    where = _describe(vid, pid, serial)
    out = subprocess.run(['ioreg', '-r', '-c', 'IOUSBHostDevice', '-l', '-a'],
                         capture_output=True, timeout=10)
    sticks = mac_sticks(vid, pid, out.stdout or b'')
    if serial:
        sticks = [s for s in sticks if s['serial'] == serial]
    if not sticks:
        raise StickError('unreadable', 'the %s is not plugged into this Mac' % where)
    if len(sticks) > 1:
        raise StickError('invalid', 'this Mac has %d USB sticks %s:%s; give the ID net '
                         'the serial of its own' % (len(sticks), vid, pid))
    for part in sticks[0]['partitions']:
        info = subprocess.run(['diskutil', 'info', '-plist', part],
                              capture_output=True, timeout=10)
        try:
            data = plistlib.loads(info.stdout)
        except Exception:  # pylint: disable=broad-except
            continue
        if data.get('MountPoint'):
            return data['MountPoint']
    raise StickError('unreadable', 'the %s is not mounted on the Mac' % where)


# --------------------------------------------------------------------------- #
# The adapter                                                                  #
# --------------------------------------------------------------------------- #

class IdUsbAdapter:
    def __init__(self, net_info: dict) -> None:
        self._vid = _norm(net_info.get('vid'))
        self._pid = _norm(net_info.get('pid'))
        self._serial = str(net_info.get('serial') or '')

    def read_id_file(self) -> Optional[str]:
        """The ID file's text, or None when the stick has no ID file."""
        if sys.platform == 'darwin':
            path = os.path.join(_mac_mount_point(self._vid, self._pid, self._serial),
                                FILE_NAME)
            try:
                with open(path, 'rb') as f:
                    return f.read(4096).decode('utf-8', 'replace')
            except FileNotFoundError:
                return None
        from lager.util import fat
        node = _linux_volume_path(self._vid, self._pid, self._serial, writing=False)
        vol = _linux_open(node, self._vid, self._pid, writable=False)
        try:
            return fat.read_file(vol, FILE_NAME).decode('utf-8', 'replace')
        except fat.FatError as exc:
            if exc.code == 'no_file':
                return None
            raise StickError(exc.code, exc.message)
        finally:
            vol.close()

    def write_id_file(self, text: str) -> None:
        """Write the ID file, then read it back to check."""
        data = str(text).encode('utf-8')
        if sys.platform == 'darwin':
            path = os.path.join(_mac_mount_point(self._vid, self._pid, self._serial),
                                FILE_NAME)
            with open(path, 'wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            with open(path, 'rb') as f:
                if f.read() != data:
                    raise StickError('io', 'the USB stick did not keep what was written')
            return
        from lager.util import fat
        node = _linux_volume_path(self._vid, self._pid, self._serial, writing=True)
        vol = _linux_open(node, self._vid, self._pid, writable=True)
        try:
            fat.write_file(vol, FILE_NAME, data)
            if fat.read_file(vol, FILE_NAME) != data:
                raise StickError('io', 'the USB stick did not keep what was written')
        except fat.FatError as exc:
            raise StickError(exc.code, exc.message)
        finally:
            vol.close()


def create_device(net_info, **_):
    return IdUsbAdapter(net_info or {})
