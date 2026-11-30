# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
The devices a ble-sniffer scan heard advertising.

``DeviceTable`` takes each advertising packet a driver reports and keeps, per
device, RSSI counts and sums and the latest advertising and scan response
payloads. It keeps no packet, so its size grows with the number of devices
heard and not with the scan time. A scan reads it with ``advertisements()``
and an RSSI measurement with ``rssi()``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from lager.protocols.ble_sniffer import advertising


@dataclass
class _Levels:
    """Count, sum and range of a set of RSSI readings in dBm."""

    packets: int = 0
    total: int = 0
    lowest: int = 0
    highest: int = 0

    def add(self, dbm: int) -> None:
        self.lowest = dbm if self.packets == 0 else min(self.lowest, dbm)
        self.highest = dbm if self.packets == 0 else max(self.highest, dbm)
        self.packets += 1
        self.total += dbm

    @property
    def mean(self) -> float:
        return self.total / self.packets

    def to_dict(self) -> dict:
        return {"packets": self.packets, "rssi_min": self.lowest,
                "rssi_mean": round(self.mean, 1), "rssi_max": self.highest}


@dataclass
class _Device:
    address: str
    address_type: str
    name: str | None = None
    levels: _Levels = field(default_factory=_Levels)
    channels: dict[int, _Levels] = field(default_factory=dict)
    pdu_types: set[int] = field(default_factory=set)
    # The latest payload of each kind; None until one was heard.
    advertised: bytes | None = None
    scan_response: bytes | None = None

    def identity(self) -> dict:
        return {"address": self.address, "address_type": self.address_type, "name": self.name}

    def rssi(self) -> dict:
        return {**self.identity(), **self.levels.to_dict(),
                "channels": [{"channel": channel, **self.channels[channel].to_dict()}
                             for channel in sorted(self.channels)]}

    def advertisement(self) -> dict:
        fields = advertising.decode(self.advertised or b"")
        # The scan response adds to what the advertisement gave: values it
        # repeats are not listed twice.
        for key, value in advertising.decode(self.scan_response or b"").items():
            if isinstance(value, list):
                fields[key] += [item for item in value if item not in fields[key]]
            elif fields[key] is None:
                fields[key] = value
        return {
            **self.identity(), "packets": self.levels.packets,
            "rssi_mean": round(self.levels.mean, 1),
            "pdu_types": [advertising.PDU_NAMES.get(kind, f"0x{kind:X}")
                          for kind in sorted(self.pdu_types)],
            "connectable": any(kind in advertising.CONNECTABLE for kind in self.pdu_types),
            "scannable": any(kind in advertising.SCANNABLE for kind in self.pdu_types),
            **fields,
            "data": None if self.advertised is None else self.advertised.hex(),
            "scan_response": None if self.scan_response is None else self.scan_response.hex(),
        }


class DeviceTable:
    """The advertising packets heard, per device.

    ``only`` is a device address (``AA:BB:CC:DD:EE:FF``); packets from any
    other device are not counted. ``packets`` is the number counted so far,
    which another thread may read for progress.
    """

    def __init__(self, only: str | None = None) -> None:
        self._only = only.replace("-", ":").upper() if only else None
        self._devices: dict[tuple[str, str], _Device] = {}
        self.packets = 0

    def add(self, address: str, address_type: str, channel: int, dbm: int,
            pdu_type: int, payload: bytes = b"") -> None:
        """Count one packet from ``address`` heard at ``dbm`` on ``channel``.

        ``address`` is uppercase with colons. ``pdu_type`` is the legacy
        advertising PDU type and ``payload`` the AD structures the packet
        carried, empty for a type that has none.
        """
        if self._only is not None and address != self._only:
            return
        device = self._devices.get((address, address_type))
        if device is None:
            device = self._devices[address, address_type] = _Device(address, address_type)
        device.levels.add(dbm)
        device.channels.setdefault(channel, _Levels()).add(dbm)
        device.pdu_types.add(pdu_type)
        if pdu_type == advertising.SCAN_RSP:
            device.scan_response = payload
        else:
            device.advertised = payload
        # A shortened name and the complete one can both arrive; keep the longer.
        name = advertising.local_name(payload)
        if name and len(name) > len(device.name or ""):
            device.name = name
        self.packets += 1

    def rssi(self) -> list[dict]:
        """One RSSI summary per device, strongest mean RSSI first.

        Each is ``{"address", "address_type", "name", "packets", "rssi_min",
        "rssi_mean", "rssi_max", "channels"}``. RSSI values are in dBm, and
        ``rssi_mean`` is the mean of the dBm readings, to 0.1 dB. ``name`` is
        None when no packet carried one. ``channels`` has ``channel`` and the
        same four statistics for each channel the device was heard on, in
        channel order.
        """
        return [device.rssi() for device in self._ordered()]

    def advertisements(self) -> list[dict]:
        """What each device advertised, strongest mean RSSI first.

        Each has ``address``, ``address_type``, ``name``, ``packets`` and
        ``rssi_mean`` as in ``rssi()``; ``pdu_types``, the names of the PDU
        types heard; ``connectable`` and ``scannable``, from those types; the
        fields of ``advertising.decode`` for the latest advertisement, with
        what the latest scan response adds; and ``data`` and
        ``scan_response``, those two payloads in hex, None for one that was
        not heard.
        """
        return [device.advertisement() for device in self._ordered()]

    def _ordered(self) -> list[_Device]:
        return sorted(self._devices.values(), key=lambda d: (-d.levels.mean, d.address))
