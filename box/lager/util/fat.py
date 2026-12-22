# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Read and write one small file in the root directory of a FAT16/FAT32 volume.

For the ID net's USB stick on a Linux Box: the Box server cannot mount
anything (it runs unprivileged), so it reads and writes the stick's file
system directly through the partition's device node, which a udev rule
(``lager box-config udev add VID:PID --block``) lets it open.

Deliberately small. Only an 8.3 name in the root directory, only files that
fit in one cluster, only FAT16 and FAT32. Anything else (FAT12, exFAT, NTFS,
a file in a subdirectory) is refused with a :class:`FatError`, never guessed
at. A write updates the file in place when it exists; otherwise it takes one
free cluster and one free directory slot, marks the cluster in every FAT
copy, and keeps a FAT32 volume's free-cluster count right.

The volume is anything with ``pread``/``pwrite`` at byte offsets from the
boot sector: :class:`FileVolume` over a device node or an image file.
"""
from __future__ import annotations

import os
import struct
import time
from dataclasses import dataclass
from typing import Optional

#: The largest file this module reads; an ID file is tens of bytes.
MAX_FILE_BYTES = 4096

_EOC16 = 0xFFFF
_EOC32 = 0x0FFFFFFF
_FSINFO_LEAD = 0x41615252
_FSINFO_STRUCT = 0x61417272


class FatError(Exception):
    """A volume or file this module will not read or write, and why.

    ``code``: ``not_fat`` (exFAT, NTFS, no file system), ``unsupported``
    (FAT12, a file too big), ``no_file``, ``full`` (no free cluster or
    directory slot), ``io``.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class FileVolume:
    """A volume at the start of an open file descriptor (device or image)."""

    def __init__(self, path: str, writable: bool = False):
        flags = os.O_RDWR if writable else os.O_RDONLY
        try:
            self.fd = os.open(path, flags)
        except OSError as exc:
            raise FatError('io', 'cannot open %s: %s' % (path, exc.strerror or exc))
        self.path = path
        if hasattr(os, 'posix_fadvise'):
            try:  # read what is on the stick, not what the page cache holds
                os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                pass

    def read(self, offset: int, size: int) -> bytes:
        data = os.pread(self.fd, size, offset)
        if len(data) != size:
            raise FatError('io', 'short read at %d from %s' % (offset, self.path))
        return data

    def write(self, offset: int, data: bytes) -> None:
        if os.pwrite(self.fd, data, offset) != len(data):
            raise FatError('io', 'short write at %d to %s' % (offset, self.path))

    def sync(self) -> None:
        os.fsync(self.fd)

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@dataclass
class _Layout:
    kind: str               # 'FAT16' or 'FAT32'
    sector: int             # bytes per sector
    cluster: int            # bytes per cluster
    fat_start: int          # byte offset of the first FAT
    fat_bytes: int          # bytes per FAT
    fats: int
    data_start: int         # byte offset of cluster 2
    clusters: int           # number of data clusters
    root_start: int = 0     # FAT16: byte offset of the fixed root directory
    root_bytes: int = 0     # FAT16: its size
    root_cluster: int = 0   # FAT32: first cluster of the root directory
    fsinfo: int = 0         # FAT32: byte offset of FSInfo, 0 when none


def _layout(vol) -> _Layout:
    boot = vol.read(0, 512)
    if boot[3:11] == b'EXFAT   ':
        raise FatError('not_fat', 'the stick is formatted exFAT; Lager reads FAT32. '
                       'Reformat it as FAT32 (MS-DOS FAT)')
    if boot[3:11] == b'NTFS    ':
        raise FatError('not_fat', 'the stick is formatted NTFS; reformat it as FAT32')
    sector, per_cluster, reserved, fats, root_entries, total16, _media, fat16 = \
        struct.unpack_from('<HBHBHHBH', boot, 11)
    total32, = struct.unpack_from('<I', boot, 32)
    if (boot[510:512] != b'\x55\xaa' or sector not in (512, 1024, 2048, 4096)
            or per_cluster == 0 or per_cluster & (per_cluster - 1) or fats == 0):
        raise FatError('not_fat', 'no FAT file system at the start of the volume')
    fat_sectors = fat16 or struct.unpack_from('<I', boot, 36)[0]
    total = total16 or total32
    root_sectors = (root_entries * 32 + sector - 1) // sector
    data_sector = reserved + fats * fat_sectors + root_sectors
    clusters = (total - data_sector) // per_cluster
    if clusters < 4085:
        raise FatError('unsupported', 'the stick is formatted FAT12; reformat it as FAT32')
    layout = _Layout(
        kind='FAT16' if clusters < 65525 else 'FAT32', sector=sector,
        cluster=sector * per_cluster, fat_start=reserved * sector,
        fat_bytes=fat_sectors * sector, fats=fats, data_start=data_sector * sector,
        clusters=clusters)
    if layout.kind == 'FAT16':
        layout.root_start = (reserved + fats * fat_sectors) * sector
        layout.root_bytes = root_sectors * sector
    else:
        layout.root_cluster = struct.unpack_from('<I', boot, 44)[0]
        fsinfo_sector = struct.unpack_from('<H', boot, 48)[0]
        if 0 < fsinfo_sector < reserved:
            layout.fsinfo = fsinfo_sector * sector
    return layout


def _short_name(name: str) -> bytes:
    """``'LAGERID.TXT'`` -> ``b'LAGERID TXT'``; only plain 8.3 upper-case names."""
    base, _, ext = name.upper().partition('.')
    if (not base or len(base) > 8 or len(ext) > 3
            or not (base + ext).replace('_', '').replace('-', '').isalnum()):
        raise ValueError('not a plain 8.3 name: %r' % name)
    return base.ljust(8).encode('ascii') + ext.ljust(3).encode('ascii')


def _cluster_offset(lay: _Layout, cluster: int) -> int:
    return lay.data_start + (cluster - 2) * lay.cluster


def _fat_entry(vol, lay: _Layout, cluster: int) -> int:
    if lay.kind == 'FAT16':
        return struct.unpack('<H', vol.read(lay.fat_start + cluster * 2, 2))[0]
    return struct.unpack('<I', vol.read(lay.fat_start + cluster * 4, 4))[0] & _EOC32


def _end_of_chain(lay: _Layout, value: int) -> bool:
    return value >= (0xFFF8 if lay.kind == 'FAT16' else 0x0FFFFFF8)


def _root_slots(vol, lay: _Layout):
    """Byte offsets of every 32-byte slot in the root directory, in order."""
    if lay.kind == 'FAT16':
        for off in range(lay.root_start, lay.root_start + lay.root_bytes, 32):
            yield off
        return
    cluster, seen = lay.root_cluster, 0
    while 2 <= cluster < lay.clusters + 2 and seen <= lay.clusters:
        base = _cluster_offset(lay, cluster)
        for off in range(base, base + lay.cluster, 32):
            yield off
        cluster = _fat_entry(vol, lay, cluster)
        seen += 1
        if _end_of_chain(lay, cluster):
            return


def _find(vol, lay: _Layout, short: bytes):
    """``(slot offset, entry bytes)`` of the live entry named *short*, or None."""
    for off in _root_slots(vol, lay):
        entry = vol.read(off, 32)
        first = entry[0]
        if first == 0x00:
            return None
        if first == 0xE5 or entry[11] == 0x0F or entry[11] & 0x08:
            continue  # deleted, a long-name piece, or the volume label
        if entry[:11] == short:
            return off, entry
    return None


def read_file(vol, name: str) -> bytes:
    """The contents of root-directory file *name*. Raises FatError."""
    lay = _layout(vol)
    found = _find(vol, lay, _short_name(name))
    if found is None:
        raise FatError('no_file', 'there is no %s at the top of the stick' % name)
    _off, entry = found
    if entry[11] & 0x10:
        raise FatError('no_file', '%s on the stick is a folder' % name)
    size = struct.unpack_from('<I', entry, 28)[0]
    if size > MAX_FILE_BYTES:
        raise FatError('unsupported', '%s is %d bytes; an ID file is far smaller'
                       % (name, size))
    cluster = struct.unpack_from('<H', entry, 26)[0]
    if lay.kind == 'FAT32':
        cluster |= struct.unpack_from('<H', entry, 20)[0] << 16
    data = b''
    while len(data) < size:
        if not 2 <= cluster < lay.clusters + 2:
            raise FatError('io', '%s on the stick has a broken cluster chain' % name)
        data += vol.read(_cluster_offset(lay, cluster), lay.cluster)
        cluster = _fat_entry(vol, lay, cluster)
    return data[:size]


def _set_fat(vol, lay: _Layout, cluster: int, value: int) -> None:
    for i in range(lay.fats):
        base = lay.fat_start + i * lay.fat_bytes
        if lay.kind == 'FAT16':
            vol.write(base + cluster * 2, struct.pack('<H', value))
        else:
            old = struct.unpack('<I', vol.read(base + cluster * 4, 4))[0]
            vol.write(base + cluster * 4, struct.pack('<I', (old & 0xF0000000) | value))


def _free_cluster(vol, lay: _Layout) -> int:
    width = 2 if lay.kind == 'FAT16' else 4
    chunk = 4096
    for start in range(2, lay.clusters + 2, chunk // width):
        count = min(chunk // width, lay.clusters + 2 - start)
        raw = vol.read(lay.fat_start + start * width, count * width)
        for i in range(count):
            value = int.from_bytes(raw[i * width:(i + 1) * width], 'little')
            if (value & _EOC32 if width == 4 else value) == 0:
                return start + i
    raise FatError('full', 'the stick has no free space')


def _fsinfo_took_one(vol, lay: _Layout, cluster: int) -> None:
    """Keep a FAT32 volume's free-cluster hint right after taking *cluster*."""
    if not lay.fsinfo:
        return
    info = vol.read(lay.fsinfo, 512)
    lead, = struct.unpack_from('<I', info, 0)
    struc, free, _nxt = struct.unpack_from('<III', info, 484)
    if lead != _FSINFO_LEAD or struc != _FSINFO_STRUCT:
        return
    if free != 0xFFFFFFFF and free > 0:
        free -= 1
    vol.write(lay.fsinfo + 488, struct.pack('<II', free, cluster + 1))


def _trim_chain(vol, lay: _Layout, first: int) -> None:
    """Make *first* the file's only cluster, freeing the rest of its chain."""
    nxt = _fat_entry(vol, lay, first)
    freed = 0
    while 2 <= nxt < lay.clusters + 2 and not _end_of_chain(lay, nxt) and freed <= lay.clusters:
        after = _fat_entry(vol, lay, nxt)
        _set_fat(vol, lay, nxt, 0)
        freed += 1
        nxt = after
    if freed:
        _set_fat(vol, lay, first, _EOC16 if lay.kind == 'FAT16' else _EOC32)
        if lay.fsinfo:
            info = vol.read(lay.fsinfo, 512)
            free, = struct.unpack_from('<I', info, 488)
            if struct.unpack_from('<I', info, 0)[0] == _FSINFO_LEAD and free != 0xFFFFFFFF:
                vol.write(lay.fsinfo + 488, struct.pack('<I', free + freed))


def _dos_time(now: Optional[float] = None):
    t = time.localtime(now)
    date = ((max(t.tm_year, 1980) - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday
    clock = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
    return date, clock


def write_file(vol, name: str, data: bytes, now: Optional[float] = None) -> None:
    """Write *data* as root-directory file *name*, creating it if needed.

    The file must fit in one cluster. Raises FatError; on success the
    volume is flushed to the device.
    """
    lay = _layout(vol)
    if len(data) > min(lay.cluster, MAX_FILE_BYTES):
        raise FatError('unsupported', 'the ID file would be %d bytes, too big' % len(data))
    short = _short_name(name)
    date, clock = _dos_time(now)
    found = _find(vol, lay, short)
    if found is not None:
        off, entry = found
        if entry[11] & 0x11:
            raise FatError('unsupported', '%s on the stick is a folder or read-only'
                           % name)
        cluster = struct.unpack_from('<H', entry, 26)[0]
        if lay.kind == 'FAT32':
            cluster |= struct.unpack_from('<H', entry, 20)[0] << 16
        if cluster != 0:
            _trim_chain(vol, lay, cluster)
        if cluster == 0:  # an empty file owns no cluster yet
            cluster = _free_cluster(vol, lay)
            _set_fat(vol, lay, cluster, _EOC16 if lay.kind == 'FAT16' else _EOC32)
            _fsinfo_took_one(vol, lay, cluster)
            vol.write(off + 20, struct.pack('<H', cluster >> 16))
            vol.write(off + 26, struct.pack('<H', cluster & 0xFFFF))
    else:
        off = None
        for slot in _root_slots(vol, lay):
            first = vol.read(slot, 1)[0]
            if first in (0x00, 0xE5):
                off = slot
                break
        if off is None:
            raise FatError('full', 'the top folder of the stick has no free entry')
        cluster = _free_cluster(vol, lay)
        _set_fat(vol, lay, cluster, _EOC16 if lay.kind == 'FAT16' else _EOC32)
        _fsinfo_took_one(vol, lay, cluster)
        entry = bytearray(32)
        entry[:11] = short
        entry[11] = 0x20  # archive
        struct.pack_into('<HHH', entry, 14, clock, date, date)
        struct.pack_into('<H', entry, 20, cluster >> 16)
        struct.pack_into('<H', entry, 26, cluster & 0xFFFF)
        vol.write(off, bytes(entry))
    vol.write(_cluster_offset(lay, cluster), data + bytes(lay.cluster - len(data)))
    vol.write(off + 22, struct.pack('<HH', clock, date))
    vol.write(off + 28, struct.pack('<I', len(data)))
    vol.sync()
