# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
hardware_service adapter for an ID net kept in a 24C02-class I2C EEPROM.

The ID net carries its own I2C wiring (adapter, its address, pins or FTDI
interface, chip address), so no i2c net is needed: the driver is built from
that wiring with the I2C dispatcher's ``_make_driver``, the code every i2c
net uses, on every adapter i2c nets support. It runs inside
hardware_service, under the adapter's ``device_id`` lock (the same lock the
adapter's i2c nets take), and on a Mac Box in the host agent.

Only the first ``RECORD_BYTES`` bytes of the chip are read or written.

``write_id_record`` is the one call that changes the chip;
``lager.safety.invoke_action`` maps it to the bench policy's ``flash``
action.
"""
from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

#: Bytes per read transaction: under every adapter's limit (U3: 52, T7: 56).
_READ_CHUNK = 16
#: A 24C02 page write takes up to 5 ms; some parts 10 ms.
_WRITE_CYCLE_S = 0.010
#: FTDI and Aardvark drivers each hold the adapter exclusively; LabJack
#: handles are shared, so nothing has to be released for them.
_EXCLUSIVE = ("ftdi", "ft232h", "ft2232h", "ft4232h", "aardvark", "totalphase")


def _exclusive(instrument: str) -> bool:
    name = (instrument or "").lower()
    return any(token in name for token in _EXCLUSIVE)


def _release_conflicting_i2c_drivers(driver_rec: dict) -> None:
    """Close cached i2c-net drivers that hold the same FTDI or Aardvark adapter.

    The caller holds the adapter's device_id lock, which every net on that
    adapter shares, so nothing else is using those drivers; the i2c net
    reopens its own on its next call.
    """
    if not _exclusive(driver_rec.get("instrument")):
        return
    from lager.hardware_service import _try_close_driver
    from lager.nets.net import Net
    from lager.protocols.i2c import dispatcher as disp

    address = driver_rec.get("address")
    interface = str((driver_rec.get("params") or {}).get("interface") or "")
    same = set()
    for rec in Net.get_local_nets():
        if rec.get("role") != "i2c" or rec.get("address") != address:
            continue
        other = str((rec.get("params") or {}).get("interface") or "")
        if interface and other and other != interface:
            continue  # another FTDI channel: a separate claim
        same.add(rec.get("name"))
    lock = getattr(disp, "_driver_cache_lock", None)
    if lock is None:
        return
    with lock:
        for name in [n for n in disp._driver_cache if n in same]:
            _try_close_driver(disp._driver_cache.pop(name))
            logger.info("id_eeprom: released i2c net %s to reach its adapter", name)


class IdEepromAdapter:
    def __init__(self, net_info: dict) -> None:
        self._driver_rec = dict(net_info.get("eeprom") or {})
        self._chip = int(net_info.get("chip_address"))

    def _open(self):
        from lager.protocols.i2c import dispatcher as disp
        _release_conflicting_i2c_drivers(self._driver_rec)
        return disp._make_driver(self._driver_rec)

    def _done(self, drv) -> None:
        if _exclusive(self._driver_rec.get("instrument")):
            from lager.hardware_service import _try_close_driver
            _try_close_driver(drv)

    def _read(self, drv, count: int) -> list:
        data: list = []
        while len(data) < count:
            n = min(_READ_CHUNK, count - len(data))
            data += [int(b) for b in drv.write_read(self._chip, [len(data)], n)]
        return data

    def read_id_record(self) -> list:
        """The ID record bytes at the start of the chip."""
        from lager.nets.id_net import RECORD_BYTES
        drv = self._open()
        try:
            return self._read(drv, RECORD_BYTES)
        finally:
            self._done(drv)

    def write_id_record(self, data) -> None:
        """Write the ID record a page at a time, then read it back to check."""
        from lager.nets.id_net import EEPROM_PAGE_BYTES, RECORD_BYTES
        payload = [int(b) & 0xFF for b in (data or [])]
        if len(payload) != RECORD_BYTES:
            raise ValueError(f"an ID record is {RECORD_BYTES} bytes, not {len(payload)}")
        drv = self._open()
        try:
            for offset in range(0, RECORD_BYTES, EEPROM_PAGE_BYTES):
                page = payload[offset:offset + EEPROM_PAGE_BYTES]
                drv.write(self._chip, [offset] + page)
                time.sleep(_WRITE_CYCLE_S)
            back = self._read(drv, RECORD_BYTES)
        finally:
            self._done(drv)
        if back != payload:
            raise RuntimeError("the EEPROM did not keep what was written (read back "
                               "differs); check its write-protect pin")


def create_device(net_info, **_):
    return IdEepromAdapter(net_info or {})
