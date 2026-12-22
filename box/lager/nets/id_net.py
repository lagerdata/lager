# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The ID net: which bench and which DUT this Box is connected to.

An ID net holds two UIDs, one for the bench and one for the DUT. What they
mean lives in the project's repository; the Box only stores and reads them.
A UID is 12 lowercase hex characters (6 random bytes), made by
``lager id new``.

The net's record says where the two UIDs are kept (``params.source``):

* ``virtual``: on the net record itself (``params.bench_uid`` and
  ``params.dut_uid``).
* ``eeprom``: in a 24C02-class I2C EEPROM the net reaches through its own
  adapter and pins (``params.adapter``, ``sda_pin``/``scl_pin`` or
  ``interface``, ``chip_address``; the adapter's address on the record).
* ``usb``: in ``LAGERID.TXT`` on a USB stick found by ``params.vid``/``pid``
  (and ``serial``).

Writes go through ``PUT /id`` on the Box, which checks the bench policy's
``flash`` permission on the ID net first. The object a script gets from
``Net.get(name, NetType.Id)`` only reads.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

ROLE = 'id'
UID_HEX_CHARS = 12
SOURCES = ('virtual', 'eeprom', 'usb')

#: The instrument name saved on an ID net record, per source. It is what
#: `lager nets` shows as the net's instrument.
INSTRUMENT_FOR_SOURCE = {
    'virtual': 'Virtual_ID',
    'eeprom': 'EEPROM_24C02',
    'usb': 'USB_Stick_ID',
}

_UID_RE = re.compile(r'^[0-9a-f]{%d}$' % UID_HEX_CHARS)


class IdError(Exception):
    """An ID that cannot be read or written, and why.

    ``code`` is one of ``invalid`` (a malformed UID or record), ``blank``
    (nothing stored yet), ``corrupt`` (stored data fails its checks),
    ``unreadable`` (the store could not be reached) and ``unsupported`` (a
    source this Box cannot use yet).
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_uid(value) -> Optional[str]:
    """A UID in canonical form, or None for "not set". Raises IdError."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise IdError('invalid', 'a UID must be text')
    text = value.strip().lower()
    if not _UID_RE.match(text):
        raise IdError('invalid', "'%s' is not a UID: a UID is %d hex characters, "
                      "as `lager id new` makes" % (value, UID_HEX_CHARS))
    return text


def source_of(record: dict) -> str:
    params = record.get('params') if isinstance(record.get('params'), dict) else {}
    return str(params.get('source') or '')


def id_records(saved_nets: List[dict]) -> List[dict]:
    return [r for r in saved_nets if isinstance(r, dict) and r.get('role') == ROLE]


def read(record: dict, timeout: Optional[float] = None) -> Dict[str, Optional[str]]:
    """``{'bench': uid|None, 'dut': uid|None}`` from the net's store. Raises IdError.

    *timeout* bounds a call to the hardware (seconds; default: the usual).
    """
    source = source_of(record)
    if source == 'virtual':
        params = record.get('params') or {}
        return {'bench': normalize_uid(params.get('bench_uid')),
                'dut': normalize_uid(params.get('dut_uid'))}
    if source == 'eeprom':
        return decode_record(bytes(_eeprom_call(record, 'read_id_record', timeout=timeout)))
    if source == 'usb':
        text = _usb_call(record, 'read_id_file', timeout=timeout)
        if text is None:
            raise IdError('blank', 'the USB stick has no %s: no ID has been written to '
                          'it' % USB_FILE_NAME)
        return decode_text(text)
    if source in SOURCES:
        raise IdError('unsupported', "this Box cannot read a '%s' ID net yet; "
                      "update the Box" % source)
    raise IdError('invalid', "ID net '%s' has no known source (params.source is %r)"
                  % (record.get('name'), source or None))


def write(record: dict, bench=..., dut=..., force: bool = False) -> dict:
    """Store new UIDs; ``...`` leaves that UID as it is, None clears it.

    Returns the record to save: the virtual source keeps its UIDs on the
    record, so the caller saves it; other sources return *record* itself.
    A store that holds something other than a valid Lager ID (``foreign``,
    ``corrupt``, ``unsupported``) is overwritten only with *force*, and then
    a UID left out is cleared rather than kept. Raises IdError.
    """
    source = source_of(record)
    if source == 'virtual':
        params = dict(record.get('params') or {})
        for value, key in ((bench, 'bench_uid'), (dut, 'dut_uid')):
            if value is ...:
                continue
            uid = normalize_uid(value)
            if uid is None:
                params.pop(key, None)
            else:
                params[key] = uid
        out = dict(record)
        out['params'] = params
        return out
    if source in ('eeprom', 'usb'):
        bench = bench if bench is ... else normalize_uid(bench)
        dut = dut if dut is ... else normalize_uid(dut)
        try:
            current = read(record)
        except IdError as exc:
            if exc.code == 'blank':
                current = {'bench': None, 'dut': None}
            elif exc.code in ('foreign', 'corrupt', 'unsupported') and force:
                current = {'bench': None, 'dut': None}
            elif exc.code in ('foreign', 'corrupt', 'unsupported'):
                raise IdError(exc.code, exc.message + '. Nothing was written; use '
                              '--force to overwrite it')
            else:
                raise
        new = {'bench': current['bench'] if bench is ... else bench,
               'dut': current['dut'] if dut is ... else dut}
        if source == 'eeprom':
            _eeprom_call(record, 'write_id_record',
                         list(encode_record(new['bench'], new['dut'])))
        else:
            _usb_call(record, 'write_id_file', encode_text(new['bench'], new['dut']))
        return record
    if source in SOURCES:
        raise IdError('unsupported', "this Box cannot write a '%s' ID net yet; "
                      "update the Box" % source)
    raise IdError('invalid', "ID net '%s' has no known source" % record.get('name'))


# --------------------------------------------------------------------------- #
# The USB stick source                                                        #
#                                                                             #
# LAGERID.TXT at the top of the stick, plain text a person can read:          #
#                                                                             #
#   lager-id 1                                                                #
#   bench 3f9a1c0b77e2                                                        #
#   dut none                                                                  #
#                                                                             #
# Blank lines and lines starting with # are ignored.                          #
# --------------------------------------------------------------------------- #

USB_FILE_NAME = 'LAGERID.TXT'
_VIDPID_RE = re.compile(r'^[0-9a-f]{4}$')


def encode_text(bench: Optional[str], dut: Optional[str]) -> str:
    bench, dut = normalize_uid(bench), normalize_uid(dut)
    return 'lager-id %d\nbench %s\ndut %s\n' % (FORMAT_VERSION, bench or 'none', dut or 'none')


def decode_text(text: str) -> Dict[str, Optional[str]]:
    """Both UIDs from an ID file's text. Raises IdError, never guesses."""
    lines = [ln.strip() for ln in str(text).splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith('#')]
    if not lines:
        raise IdError('blank', 'the %s on the USB stick is empty' % USB_FILE_NAME)
    head = lines[0].split()
    if len(head) != 2 or head[0] != 'lager-id':
        raise IdError('foreign', 'the %s on the USB stick is not a Lager ID file'
                      % USB_FILE_NAME)
    if head[1] != str(FORMAT_VERSION):
        raise IdError('unsupported', 'the %s on the USB stick is format %s, which this '
                      'Box cannot read; update the Box' % (USB_FILE_NAME, head[1]))
    values = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) != 2 or parts[0] not in ('bench', 'dut') or parts[0] in values:
            raise IdError('corrupt', 'the %s on the USB stick has a line Lager does not '
                          'understand: %r' % (USB_FILE_NAME, line))
        values[parts[0]] = parts[1]
    missing = [k for k in ('bench', 'dut') if k not in values]
    if missing:
        raise IdError('corrupt', 'the %s on the USB stick has no %s line'
                      % (USB_FILE_NAME, ' or '.join(missing)))
    out = {}
    for key in ('bench', 'dut'):
        value = values[key]
        if value == 'none':
            out[key] = None
            continue
        try:
            out[key] = normalize_uid(value)
        except IdError:
            raise IdError('corrupt', 'the %s on the USB stick has %s %r, which is not a '
                          'UID' % (USB_FILE_NAME, key, value))
    return out


def usb_net_info(record: dict) -> dict:
    """What ``id_usb_hs`` needs, checked. Raises IdError."""
    params = record.get('params') or {}
    vid = str(params.get('vid') or '').lower()
    pid = str(params.get('pid') or '').lower()
    if not (_VIDPID_RE.match(vid) and _VIDPID_RE.match(pid)):
        raise IdError('invalid', "ID net '%s' does not state its USB stick's VID:PID "
                      "(4 hex digits each)" % record.get('name'))
    serial = str(params.get('serial') or '')
    return {'name': record.get('name'), 'instrument': 'USB_Stick_ID', 'vid': vid,
            'pid': pid, 'serial': serial,
            'device_id': 'usb-stick:%s:%s:%s' % (vid, pid, serial)}


def _usb_call(record: dict, function: str, *args, timeout: Optional[float] = None):
    """Run *function* of ``id_usb_hs`` in hardware_service. Raises IdError."""
    from .device import ConnectionFailed, Device, DeviceError
    net_info = usb_net_info(record)
    try:
        return Device('id_usb_hs', net_info, timeout=timeout).invoke(function, *args)
    except (DeviceError, ConnectionFailed) as exc:
        raise IdError('unreadable', 'could not reach the ID file on the USB stick '
                      '%s:%s: %s' % (net_info['vid'], net_info['pid'], exc))


# --------------------------------------------------------------------------- #
# The EEPROM source                                                           #
# --------------------------------------------------------------------------- #

#: Adapters an EEPROM ID net may use, and the wiring each must state.
EEPROM_ADAPTERS = {
    'LabJack_T7': ('sda_pin', 'scl_pin'),
    'LabJack_U3': ('sda_pin', 'scl_pin'),
    'FTDI_FT232H': (),
    'FTDI_FT2232H': ('interface',),
    'FTDI_FT4232H': ('interface',),
    'Aardvark': (),
}
CHIP_ADDRESSES = range(0x50, 0x58)  # 24C02 A2-A0 select one of eight


def eeprom_driver_record(record: dict) -> dict:
    """The i2c record the I2C dispatcher builds the EEPROM's driver from."""
    params = record.get('params') or {}
    adapter = params.get('adapter')
    if adapter not in EEPROM_ADAPTERS:
        raise IdError('invalid', "ID net '%s': adapter %r is not one an EEPROM ID can "
                      "use (%s)" % (record.get('name'), adapter,
                                    ', '.join(EEPROM_ADAPTERS)))
    missing = [k for k in EEPROM_ADAPTERS[adapter] if params.get(k) in (None, '')]
    if params.get('chip_address') is None:
        missing.append('chip_address')
    if missing:
        raise IdError('invalid', "ID net '%s' does not state its %s"
                      % (record.get('name'), ', '.join(missing)))
    if int(params['chip_address']) not in CHIP_ADDRESSES:
        raise IdError('invalid', "ID net '%s': chip address 0x%02x is not a 24C02 "
                      "address (0x50-0x57)" % (record.get('name'),
                                               int(params['chip_address'])))
    i2c_params = {k: params[k] for k in ('sda_pin', 'scl_pin', 'interface')
                  if params.get(k) not in (None, '')}
    return {'name': record.get('name'), 'role': 'i2c', 'instrument': adapter,
            'address': record.get('address') or '', 'pin': '', 'params': i2c_params}


def _eeprom_call(record: dict, function: str, *args, timeout: Optional[float] = None):
    """Run *function* of ``id_eeprom_hs`` in hardware_service. Raises IdError."""
    from .device import ConnectionFailed, Device, DeviceError
    from .device_identity import physical_device_id
    driver_rec = eeprom_driver_record(record)
    net_info = {
        'name': record.get('name'),
        'instrument': driver_rec['instrument'],
        # The adapter's own lock key, so the EEPROM waits for the adapter's
        # i2c nets and they wait for it.
        'device_id': physical_device_id('i2c', driver_rec['instrument'], driver_rec),
        'eeprom': driver_rec,
        'chip_address': int(record['params']['chip_address']),
    }
    try:
        return Device('id_eeprom_hs', net_info, timeout=timeout).invoke(function, *args)
    except (DeviceError, ConnectionFailed) as exc:
        where = _describe_wiring(record)
        raise IdError('unreadable', 'could not reach the ID EEPROM (%s): %s'
                      % (where, exc))


def _describe_wiring(record: dict) -> str:
    params = record.get('params') or {}
    parts = [str(params.get('adapter'))]
    if params.get('sda_pin') is not None:
        parts.append('SDA DIO%s SCL DIO%s' % (params.get('sda_pin'), params.get('scl_pin')))
    if params.get('interface'):
        parts.append('interface %s' % params['interface'])
    if params.get('chip_address') is not None:
        parts.append('chip 0x%02x' % int(params['chip_address']))
    return ', '.join(parts)


# --------------------------------------------------------------------------- #
# The EEPROM record                                                           #
#                                                                             #
# The first RECORD_BYTES bytes of a 24C02-class EEPROM (256 bytes, 8-byte     #
# pages). The rest of the chip is never read or written.                      #
#                                                                             #
#   0-3   marker b"LGID"                                                      #
#   4     format version (1)                                                  #
#   5     flags: bit 0 = bench UID set, bit 1 = DUT UID set                   #
#   6-11  bench UID (6 bytes; zeros when not set)                             #
#   12-17 DUT UID (6 bytes; zeros when not set)                               #
#   18-19 CRC-16/CCITT-FALSE of bytes 0-17, big-endian                        #
# --------------------------------------------------------------------------- #

MARKER = b'LGID'
FORMAT_VERSION = 1
RECORD_BYTES = 20
EEPROM_BYTES = 256
EEPROM_PAGE_BYTES = 8
_UID_BYTES = UID_HEX_CHARS // 2
_BENCH_SET, _DUT_SET = 0x01, 0x02


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF): b'123456789' -> 0x29B1."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def encode_record(bench: Optional[str], dut: Optional[str]) -> bytes:
    """The RECORD_BYTES bytes that hold *bench* and *dut* (either may be None)."""
    bench, dut = normalize_uid(bench), normalize_uid(dut)
    flags = (_BENCH_SET if bench else 0) | (_DUT_SET if dut else 0)
    body = (MARKER + bytes([FORMAT_VERSION, flags])
            + (bytes.fromhex(bench) if bench else bytes(_UID_BYTES))
            + (bytes.fromhex(dut) if dut else bytes(_UID_BYTES)))
    return body + crc16(body).to_bytes(2, 'big')


def decode_record(data: bytes) -> Dict[str, Optional[str]]:
    """Both UIDs from the start of an EEPROM. Raises IdError, never guesses.

    ``blank``: an erased chip (all 0xFF or all 0x00). ``foreign``: no Lager
    marker, so the chip holds something else. ``unsupported``: written by a
    newer Lager. ``corrupt``: the marker is there but the checksum fails.
    """
    data = bytes(data[:RECORD_BYTES])
    if len(data) < RECORD_BYTES:
        raise IdError('unreadable', 'read %d bytes from the EEPROM, expected %d'
                      % (len(data), RECORD_BYTES))
    if data in (b'\xff' * RECORD_BYTES, bytes(RECORD_BYTES)):
        raise IdError('blank', 'the EEPROM is blank: no ID has been written to it')
    if data[:4] != MARKER:
        raise IdError('foreign', 'the EEPROM does not hold a Lager ID (no LGID '
                      'marker); it may be used for something else')
    if data[4] != FORMAT_VERSION:
        raise IdError('unsupported', 'the EEPROM holds a Lager ID in format %d, '
                      'which this Box cannot read; update the Box' % data[4])
    if crc16(data[:18]) != int.from_bytes(data[18:20], 'big'):
        raise IdError('corrupt', 'the Lager ID on the EEPROM fails its checksum')
    flags = data[5]
    return {'bench': data[6:12].hex() if flags & _BENCH_SET else None,
            'dut': data[12:18].hex() if flags & _DUT_SET else None}


class IdNet:
    """What ``Net.get(name, NetType.Id)`` returns: the ID net, read-only.

    ``read()`` returns ``{'bench': uid or None, 'dut': uid or None}`` and
    raises :class:`IdError` when the store cannot be read. To change the
    UIDs, use ``lager id set``.
    """

    def __init__(self, name: str, record: dict):
        self.name = name
        self._record = dict(record)

    @property
    def source(self) -> str:
        """Where the UIDs are kept: ``virtual``, ``eeprom`` or ``usb``."""
        return source_of(self._record)

    def read(self) -> Dict[str, Optional[str]]:
        """Both UIDs: ``{'bench': uid or None, 'dut': uid or None}``."""
        return read(self._record)

    @property
    def bench_uid(self) -> Optional[str]:
        """The bench UID, or None when it is not set."""
        return self.read()['bench']

    @property
    def dut_uid(self) -> Optional[str]:
        """The DUT UID, or None when it is not set."""
        return self.read()['dut']

    def __repr__(self) -> str:
        return '<IdNet %s source=%s>' % (self.name, self.source or '?')
