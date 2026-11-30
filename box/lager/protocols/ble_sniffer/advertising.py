# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Bluetooth LE legacy advertising: PDU types and the AD structures of a payload.

An advertising or scan response payload is a sequence of AD structures: a
length byte, a type byte and ``length - 1`` data bytes. A zero length byte
ends the sequence; the bytes after it are padding. The AD types are the ones
in the Bluetooth Assigned Numbers document.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Legacy advertising PDU types that a device sends from its own address.
ADV_IND = 0x0
ADV_DIRECT_IND = 0x1
ADV_NONCONN_IND = 0x2
SCAN_RSP = 0x4
ADV_SCAN_IND = 0x6
PDU_NAMES = {ADV_IND: "ADV_IND", ADV_DIRECT_IND: "ADV_DIRECT_IND",
             ADV_NONCONN_IND: "ADV_NONCONN_IND", SCAN_RSP: "SCAN_RSP",
             ADV_SCAN_IND: "ADV_SCAN_IND"}
#: PDU types that accept a connection request, and those that accept a scan request.
CONNECTABLE = (ADV_IND, ADV_DIRECT_IND)
SCANNABLE = (ADV_IND, ADV_SCAN_IND)

_AD_FLAGS = 0x01
# AD type -> UUID size in bytes, for the service UUID lists and for service data.
_AD_SERVICE_LISTS = {0x02: 2, 0x03: 2, 0x04: 4, 0x05: 4, 0x06: 16, 0x07: 16}
_AD_SERVICE_DATA = {0x16: 2, 0x20: 4, 0x21: 16}
_AD_SHORT_NAME = 0x08
_AD_COMPLETE_NAME = 0x09
_AD_TX_POWER = 0x0A
_AD_APPEARANCE = 0x19
_AD_MANUFACTURER = 0xFF
# Bytes in a 16-bit field (appearance, company number) and in a 128-bit UUID.
_U16 = 2
_UUID128 = 16


def ad_structures(payload: bytes) -> Iterator[tuple[int, bytes]]:
    """``(AD type, data)`` for each AD structure of a payload.

    A structure whose length runs past the end of the payload gives the bytes
    that are there.
    """
    i = 0
    while i + 1 < len(payload) and payload[i]:
        length = payload[i]
        yield payload[i + 1], payload[i + 2:i + 1 + length]
        i += 1 + length


def local_name(payload: bytes) -> str | None:
    """The first local name in a payload, shortened or complete, or None."""
    for ad_type, data in ad_structures(payload):
        if ad_type in (_AD_SHORT_NAME, _AD_COMPLETE_NAME):
            return data.decode("utf-8", errors="replace")
    return None


def _uuid(data: bytes) -> str:
    # UUIDs are sent least significant byte first. 16- and 32-bit ones are
    # written as hex digits, 128-bit ones in the usual grouped form.
    if len(data) == _UUID128:
        return str(uuid.UUID(bytes=data[::-1])).upper()
    return data[::-1].hex().upper()


def decode(payload: bytes) -> dict:
    """The common fields of a payload.

    Returns ``{"flags", "tx_power", "appearance", "services", "service_data",
    "manufacturer_data"}``. ``flags`` and ``appearance`` are the raw numbers
    and ``tx_power`` is in dBm; each is None when the payload has none.
    ``services`` lists service UUIDs, complete and incomplete lists together.
    ``service_data`` is a list of ``{"uuid", "data"}`` and
    ``manufacturer_data`` one of ``{"company_id", "data"}``, where ``data``
    is hex and ``company_id`` the Bluetooth SIG company number. A structure
    too short for its type is skipped.
    """
    fields: dict = {"flags": None, "tx_power": None, "appearance": None, "services": [],
                    "service_data": [], "manufacturer_data": []}
    for ad_type, data in ad_structures(payload):
        if ad_type == _AD_FLAGS and data:
            fields["flags"] = data[0]
        elif ad_type == _AD_TX_POWER and data:
            fields["tx_power"] = int.from_bytes(data[:1], "little", signed=True)
        elif ad_type == _AD_APPEARANCE and len(data) >= _U16:
            fields["appearance"] = int.from_bytes(data[:_U16], "little")
        elif ad_type in _AD_SERVICE_LISTS:
            size = _AD_SERVICE_LISTS[ad_type]
            fields["services"] += [_uuid(data[i:i + size])
                                   for i in range(0, len(data) - size + 1, size)]
        elif ad_type in _AD_SERVICE_DATA and len(data) >= _AD_SERVICE_DATA[ad_type]:
            size = _AD_SERVICE_DATA[ad_type]
            fields["service_data"].append({"uuid": _uuid(data[:size]), "data": data[size:].hex()})
        elif ad_type == _AD_MANUFACTURER and len(data) >= _U16:
            fields["manufacturer_data"].append(
                {"company_id": int.from_bytes(data[:_U16], "little"), "data": data[_U16:].hex()})
    return fields
