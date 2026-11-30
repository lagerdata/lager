# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the ``ble-sniffer`` net role and its nRF Sniffer driver.

The driver talks to ``FakeFirmware``, an in-process stand-in for the serial
port that decodes the host's requests and answers the way firmware 5.0.0 did
on a bench dongle: protocol-3 frames, a backlog of empty PING_RESP frames on
open, and advertising PDU events once scanning starts. A fake clock advances
on every read, so captures, scans and RSSI measurements finish without
waiting. The frame bytes come from a real capture. The /net/command handler is exercised with ``Net`` mocked and
the driver replaced, as in test_dmm_siglent_sdm3065x.py.
"""

from __future__ import annotations

import os
import pathlib
import struct
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import serial
from flask import Flask
from lager.exceptions import BleSnifferBackendError
from lager.http_handlers import net_command
from lager.http_handlers.usb_scanner import CHANNEL_MAPS, SUPPORTED_USB
from lager.nets.constants import NetType
from lager.protocols.ble_sniffer import advertising, ble_sniffer_net, capture_jobs, dispatcher
from lager.protocols.ble_sniffer import nrf_sniffer as nrf
from lager.protocols.ble_sniffer.ble_sniffer_net import (
    BleSnifferBusyError,
    BleSnifferNet,
    CaptureOptions,
    ScanOptions,
)
from lager.protocols.ble_sniffer.devices import DeviceTable

_SERIAL = "C2E15977A9D11709"
_ADDRESS = f"USB0::0x1915::0x522A::{_SERIAL}::INSTR"
_SAVED = [{"name": "sniffer1", "role": "ble-sniffer", "instrument": "Nordic_nRF_Sniffer",
           "address": _ADDRESS}]

# An ADV_NONCONN_IND from 45:83:A7:51:5E:C9 as firmware 5.0.0 sent it (unescaped),
# and the same packet as nrfutil-ble-sniffer 0.22.0 wrote it to a pcap record
# after its board ID byte: the S1 byte after "42 17" gone and the length one less.
_REAL_FRAME = bytes.fromhex(
    "2b0003c109020a0125390000ccfa06a6d6be898e421700c95e51a78345"
    "02011a0dff4c00160800466b0b77cf79a60f6776")
_REAL_PCAP_FRAME = bytes.fromhex(
    "2a0003c109020a0125390000ccfa06a6d6be898e4217c95e51a78345"
    "02011a0dff4c00160800466b0b77cf79a60f6776")


def _pcap_bytes(records: int, truncated_tail: bool = False) -> bytes:
    """A little-endian classic pcap with ``records`` 4-byte records."""
    data = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 272)
    for i in range(records):
        data += struct.pack("<IIII", 1700000000 + i, 0, 4, 4) + b"\x01\x02\x03\x04"
    if truncated_tail:
        data += struct.pack("<IIII", 1700000099, 0, 8, 8) + b"\x01\x02"
    return data


def _frame(packet_id: int, payload: bytes, counter: int = 0, version: int = 3) -> bytes:
    """A protocol-2 or -3 firmware frame, unescaped."""
    return struct.pack("<HBHB", len(payload), version, counter, packet_id) + payload


def _meta(flags: int, rssi: int, ts_us: int, channel: int = 37) -> bytes:
    return bytes((10, flags, channel, -rssi, 0, 0)) + struct.pack("<I", ts_us)


def _ad(ad_type: int, data: bytes) -> bytes:
    """One AD structure."""
    return bytes((len(data) + 1, ad_type)) + data


def _adv_event(address: str, *, random: bool = True, name: str | None = None,
               rssi: int = -50, coded: bool = False, crc_ok: bool = True,
               ts_us: int = 0, channel: int = 37, pdu_type: int = 0x0,
               ad: bytes | None = None) -> bytes:
    """A protocol-3 EVENT_PACKET_ADV_PDU frame, with the S1 byte.

    An ADV_IND with flags and, if given, a complete name, unless ``pdu_type``
    or ``ad`` (the whole payload after AdvA) say otherwise.
    """
    if ad is None:
        ad = bytes.fromhex("020106") + (_ad(0x09, name.encode()) if name is not None else b"")
    adv_a = bytes.fromhex(address.replace(":", ""))[::-1]
    header = bytes(((0x40 if random else 0x00) | pdu_type, len(adv_a) + len(ad)))
    flags = (0x01 if crc_ok else 0x00) | ((2 if coded else 0) << 4)
    ble = bytes.fromhex("d6be898e") + (b"\x00" if coded else b"") + header + b"\x00"
    return _frame(0x02, _meta(flags, rssi, ts_us, channel) + ble + adv_a + ad + bytes(3))


def _data_event(rssi: int = -80, ts_us: int = 0) -> bytes:
    """A protocol-3 EVENT_PACKET_DATA_PDU frame: an empty LL data PDU, with the S1 byte."""
    ble = bytes.fromhex("11223344") + bytes((0x01, 0x00)) + b"\x00"
    return _frame(0x06, _meta(0x01, rssi, ts_us) + ble + bytes(3))


def _parsed(raw: bytes) -> nrf.Frame:
    frame = nrf.parse_frame(raw)
    assert frame is not None
    return frame


class FakeFirmware:
    """A serial port with nRF Sniffer firmware 5.0.0 behind it.

    ``adverts`` are sent, two per read, in a loop once ``REQ_SCAN_CONT``
    arrives. ``silent`` firmware answers nothing; ``version_frame`` replaces
    the version answer. ``fail_after`` reads into a scan, reads raise
    ``SerialException`` as an unplugged dongle does; ``on_scan_read`` is
    called on every read while scanning. ``requests`` lists the decoded
    ``(packet_id, payload)`` the host sent.
    """

    def __init__(self, clock: list[float], adverts: list[bytes] | None = None,
                 silent: bool = False, version_frame: bytes | None = None,
                 fail_after: int | None = None, on_scan_read=None) -> None:
        self._clock = clock
        self._adverts = adverts or []
        self._silent = silent
        self._version_frame = version_frame or _frame(0x1C, b"5.0.0")
        self._fail_after = fail_after
        self._on_scan_read = on_scan_read
        self._decoder = nrf.SlipDecoder()
        self._scanning = False
        self._scan_reads = 0
        self._sent = 0
        # Queued while the port was closed. Reads return at most 40 bytes, so
        # advertising frames arrive split across reads.
        self._out = b"".join(nrf.slip_encode(_frame(0x0E, b"", i)) for i in range(5))
        self.requests: list[tuple[int, bytes]] = []
        self.closed = False

    def write(self, data: bytes) -> int:
        if self._fail_after is not None and self._scan_reads >= self._fail_after:
            raise serial.SerialException("write failed: [Errno 5] Input/output error")
        for frame in self._decoder.feed(data):
            assert frame[0] == 6 and frame[2] == 1, "host requests use protocol 1"
            packet_id, payload = frame[5], frame[6:6 + frame[1]]
            self.requests.append((packet_id, payload))
            if self._silent:
                continue
            if packet_id == 0x1B:
                self._out += nrf.slip_encode(self._version_frame)
            elif packet_id == 0x07:
                self._scanning = True
            elif packet_id == 0xFE:
                self._scanning = False
        return len(data)

    def read(self, size: int = 1) -> bytes:
        self._clock[0] += 0.1
        if self._scanning:
            self._scan_reads += 1
            if self._fail_after is not None and self._scan_reads > self._fail_after:
                raise serial.SerialException("read failed: [Errno 5] Input/output error")
            if self._on_scan_read is not None:
                self._on_scan_read(self._scan_reads)
            for _ in range(2 if self._adverts else 0):
                self._out += nrf.slip_encode(self._adverts[self._sent % len(self._adverts)])
                self._sent += 1
        chunk, self._out = self._out[:min(size, 40)], self._out[min(size, 40):]
        return chunk

    def close(self) -> None:
        self.closed = True

    def ids(self) -> list[int]:
        return [packet_id for packet_id, _ in self.requests]

    def payloads(self, packet_id: int) -> list[bytes]:
        return [payload for pid, payload in self.requests if pid == packet_id]


@pytest.fixture
def clock(monkeypatch):
    """A fake monotonic clock for the driver, advanced by ``FakeFirmware.read``."""
    now = [1000.0]
    fake = SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1.7e9 + now[0],
                           sleep=time.sleep)
    monkeypatch.setattr(nrf, "time", fake)
    monkeypatch.setattr(ble_sniffer_net, "time", fake)  # the measured duration
    return now


@pytest.fixture
def firmware(clock, monkeypatch):
    """Install a ``FakeFirmware`` as the sniffer port and return it."""
    def install(**kwargs):
        fw = FakeFirmware(clock, **kwargs)
        monkeypatch.setattr(nrf, "open_serial", lambda port: fw)
        return fw
    return install


@pytest.fixture
def driver(tmp_path, monkeypatch):
    """A driver whose tty resolves and whose lock files live in tmp_path."""
    monkeypatch.setattr(ble_sniffer_net, "_LOCK_DIR", tmp_path)
    monkeypatch.setattr(nrf, "find_sniffer_tty", lambda serial: "/dev/ttyACM9")
    return nrf.NrfSniffer({"name": "sniffer1", "address": _ADDRESS})


def _records(path) -> list[tuple[float, bytes]]:
    """``(timestamp, record)`` for each record of a little-endian pcap."""
    data = path.read_bytes()
    assert struct.unpack("<IHHiIII", data[:24])[6] == 272
    records, offset = [], 24
    while offset < len(data):
        seconds, micros, length, _ = struct.unpack("<IIII", data[offset:offset + 16])
        records.append((seconds + micros / 1e6, data[offset + 16:offset + 16 + length]))
        offset += 16 + length
    return records


class StubDriver(ble_sniffer_net.BleSnifferBase):
    """The smallest driver on ``BleSnifferBase``: what a second sniffer model would write.

    It writes ``records`` one-byte records, then waits for the duration or a
    stop. ``fail_before`` raises before recording starts; ``lose`` raises
    ``DeviceLost`` after the records.
    """

    LINKTYPE = 147  # LINKTYPE_USER0

    def __init__(self, identity: str | None = None, port: str | None = "/dev/stub0",
                 records: int = 2, fail_before: str | None = None, lose: bool = False) -> None:
        self.identity = identity or uuid.uuid4().hex
        self._port = port
        self._records = records
        self._fail_before = fail_before
        self._lose = lose

    def port(self) -> str | None:
        return self._port

    def missing_message(self) -> str:
        return f"Stub {self.identity} is not connected"

    def _record(self, port, options, ctx):
        if self._fail_before:
            raise BleSnifferBackendError(self._fail_before)
        ctx.started()
        for i in range(self._records):
            ctx.writer.write(bytes((i,)), 1.7e9 + i)
        if self._lose:
            raise ble_sniffer_net.DeviceLost("read failed")
        ctx.stop.wait(options.duration)
        return {"extra": port}


class ScanStubDriver(StubDriver):
    """A ``StubDriver`` that also scans: ``records`` ADV_IND packets from one device."""

    def _scan(self, port, options, ctx):
        self.options = options
        if self._fail_before:
            raise BleSnifferBackendError(self._fail_before)
        ctx.started()
        for i in range(self._records):
            ctx.table.add("AA:BB:CC:DD:EE:FF", "random", 37 + i % 3, -50 - i,
                          advertising.ADV_IND, _ad(0x09, b"DUT"))
        if self._lose:
            raise ble_sniffer_net.DeviceLost("read failed")
        ctx.stop.wait(options.duration)
        return {"extra": port}


@pytest.fixture
def locks(tmp_path, monkeypatch):
    """Lock files in tmp_path."""
    monkeypatch.setattr(ble_sniffer_net, "_LOCK_DIR", tmp_path)


class TestBaseDriver:

    def test_template_does_the_common_work(self, locks, tmp_path):
        drv = StubDriver(records=3)
        out = tmp_path / "c.pcap"
        stop_soon = threading.Timer(0.1, ble_sniffer_net.request_stop, (drv.identity,))
        stop_soon.start()
        result = drv.capture(CaptureOptions(duration=30), out)
        assert result["extra"] == "/dev/stub0" and result["port"] == "/dev/stub0"
        assert result["packets"] == 3 and result["stopped"] is True
        assert 0.05 < result["duration"] < 5
        assert struct.unpack("<IHHiIII", out.read_bytes()[:24])[6] == 147
        assert not out.with_name("c.pcap.part").exists()
        assert not ble_sniffer_net.is_locked(drv.identity)

    def test_device_lost_keeps_the_records(self, locks, tmp_path):
        drv = StubDriver(records=2, lose=True)
        out = tmp_path / "c.pcap"
        with pytest.raises(BleSnifferBackendError, match="The 2 packets recorded"):
            drv.capture(CaptureOptions(duration=1), out)
        assert ble_sniffer_net.count_pcap_packets(out) == 2

    def test_device_lost_before_any_record(self, locks, tmp_path):
        out = tmp_path / "c.pcap"
        with pytest.raises(BleSnifferBackendError, match="stopped answering \\(read failed\\)"):
            StubDriver(records=0, lose=True).capture(CaptureOptions(duration=1), out)
        assert not out.exists() and not out.with_name("c.pcap.part").exists()

    def test_missing_device_uses_the_driver_message(self, locks, tmp_path):
        drv = StubDriver(port=None)
        with pytest.raises(BleSnifferBackendError, match="Stub .* is not connected"):
            drv.capture(CaptureOptions(duration=1), tmp_path / "c.pcap")
        assert drv.status() == {"serial": drv.identity, "port": None, "present": False,
                                "busy": False}

    def test_rssi_template_does_the_common_work(self, locks, tmp_path):
        drv = ScanStubDriver(records=3)
        stop_soon = threading.Timer(0.1, ble_sniffer_net.request_stop, (drv.identity,))
        stop_soon.start()
        result = drv.measure_rssi(ScanOptions(duration=30))
        assert result["extra"] == "/dev/stub0" and result["port"] == "/dev/stub0"
        assert result["packets"] == 3 and result["stopped"] is True
        assert 0.05 < result["duration"] < 5
        assert [d["address"] for d in result["devices"]] == ["AA:BB:CC:DD:EE:FF"]
        assert not ble_sniffer_net.is_locked(drv.identity)
        assert ble_sniffer_net.request_stop(drv.identity) is False
        # Only the lock file: a measurement writes nothing else.
        assert [p.name for p in tmp_path.iterdir()] == [f"lager-ble-sniffer-{drv.identity}.lock"]

    def test_scan_reports_what_was_advertised(self, locks):
        drv = ScanStubDriver(records=3)
        threading.Timer(0.1, ble_sniffer_net.request_stop, (drv.identity,)).start()
        result = drv.scan(ScanOptions(duration=30))
        assert result["extra"] == "/dev/stub0" and result["port"] == "/dev/stub0"
        assert result["packets"] == 3 and result["stopped"] is True
        device, = result["devices"]
        assert (device["name"], device["pdu_types"], device["rssi_mean"]) == (
            "DUT", ["ADV_IND"], -51.0)
        assert "channels" not in device
        assert not ble_sniffer_net.is_locked(drv.identity)

    def test_scan_device_lost(self, locks):
        with pytest.raises(BleSnifferBackendError,
                           match=r"stopped answering during the scan \(read failed\)"):
            ScanStubDriver(records=2, lose=True).scan(ScanOptions(duration=1))

    def test_rssi_device_lost(self, locks):
        drv = ScanStubDriver(records=2, lose=True)
        with pytest.raises(BleSnifferBackendError,
                           match=r"stopped answering during the RSSI measurement \(read failed\)"):
            drv.measure_rssi(ScanOptions(duration=1))
        assert not ble_sniffer_net.is_locked(drv.identity)

    def test_rssi_on_a_driver_without_it(self, locks):
        drv = StubDriver()
        with pytest.raises(BleSnifferBackendError, match="cannot scan for devices or measure RSSI"):
            drv.measure_rssi(ScanOptions(duration=1))
        assert not ble_sniffer_net.is_locked(drv.identity)

    def test_rssi_missing_device_and_bad_options(self, locks):
        with pytest.raises(BleSnifferBackendError, match="Stub .* is not connected"):
            ScanStubDriver(port=None).measure_rssi(ScanOptions(duration=1))
        with pytest.raises(ValueError, match="between 1 and 86400"):
            ScanStubDriver().measure_rssi(ScanOptions(duration=0))


class TestAdvertisingData:

    def test_structures_stop_at_padding_and_keep_a_cut_one(self):
        payload = _ad(0x01, b"\x06") + _ad(0x09, b"DUT") + bytes(3) + _ad(0x0A, b"\x04")
        assert list(advertising.ad_structures(payload)) == [(0x01, b"\x06"), (0x09, b"DUT")]
        # A length that runs past the end gives the bytes that are there.
        assert list(advertising.ad_structures(b"\x09\x09Therm")) == [(0x09, b"Therm")]
        assert list(advertising.ad_structures(b"")) == []

    def test_local_name_takes_the_first_name(self):
        assert advertising.local_name(_ad(0x08, b"Th") + _ad(0x09, b"Thermometer")) == "Th"
        assert advertising.local_name(_ad(0x01, b"\x06")) is None
        assert advertising.local_name(_ad(0x09, b"caf\xc3\xa9")) == "caf\u00e9"

    def test_decode_reads_the_common_fields(self):
        nus = bytes.fromhex("6e400001b5a3f393e0a9e50e24dcca9e")[::-1]
        payload = (_ad(0x01, b"\x06") + _ad(0x0A, b"\xf4") + _ad(0x19, b"\xc1\x03")
                   + _ad(0x03, b"\x0f\x18\x0a\x18") + _ad(0x07, nus)
                   + _ad(0x16, b"\x9f\xfe\x01\x02") + _ad(0xFF, b"\x4c\x00\x10\x05"))
        assert advertising.decode(payload) == {
            "flags": 6, "tx_power": -12, "appearance": 0x03C1,
            "services": ["180F", "180A", "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"],
            "service_data": [{"uuid": "FE9F", "data": "0102"}],
            "manufacturer_data": [{"company_id": 0x004C, "data": "1005"}]}

    def test_decode_skips_what_is_too_short(self):
        payload = (_ad(0x19, b"\x01") + _ad(0xFF, b"\x4c") + _ad(0x16, b"\x9f")
                   + _ad(0x03, b"\x0f\x18\x0a") + _ad(0x05, b"\x78\x56\x34\x12"))
        assert advertising.decode(payload) == {
            "flags": None, "tx_power": None, "appearance": None,
            "services": ["180F", "12345678"], "service_data": [], "manufacturer_data": []}


class TestDeviceTable:

    def test_rssi_statistics_per_device_and_channel(self):
        table = DeviceTable()
        for channel, dbm in ((37, -60), (38, -64), (37, -61), (39, -70)):
            table.add("11:22:33:44:55:66", "random", channel, dbm, advertising.ADV_NONCONN_IND)
        table.add("AA:BB:CC:DD:EE:FF", "public", 38, -40, advertising.ADV_IND, _ad(0x09, b"DUT"))
        assert table.packets == 5
        near, far = table.rssi()  # strongest mean first
        assert near == {
            "address": "AA:BB:CC:DD:EE:FF", "address_type": "public", "name": "DUT",
            "packets": 1, "rssi_min": -40, "rssi_mean": -40.0, "rssi_max": -40,
            "channels": [{"channel": 38, "packets": 1, "rssi_min": -40, "rssi_mean": -40.0,
                          "rssi_max": -40}]}
        assert far["name"] is None
        assert (far["packets"], far["rssi_min"], far["rssi_mean"], far["rssi_max"]) == (
            4, -70, -63.8, -60)
        assert far["channels"] == [
            {"channel": 37, "packets": 2, "rssi_min": -61, "rssi_mean": -60.5, "rssi_max": -60},
            {"channel": 38, "packets": 1, "rssi_min": -64, "rssi_mean": -64.0, "rssi_max": -64},
            {"channel": 39, "packets": 1, "rssi_min": -70, "rssi_mean": -70.0, "rssi_max": -70}]

    def test_the_longer_name_is_kept(self):
        table = DeviceTable()
        for name in (b"Thermo", None, b"Thermometer", b"Th", b""):
            table.add("11:22:33:44:55:66", "random", 37, -50, advertising.ADV_IND,
                      b"" if name is None else _ad(0x09, name))
        assert table.rssi()[0]["name"] == "Thermometer"

    def test_only_keeps_one_address_however_it_is_written(self):
        table = DeviceTable(only="aa-bb-cc-dd-ee-ff")
        table.add("AA:BB:CC:DD:EE:FF", "random", 37, -50, advertising.ADV_IND)
        table.add("11:22:33:44:55:66", "random", 37, -30, advertising.ADV_IND)
        assert table.packets == 1
        assert [d["address"] for d in table.rssi()] == ["AA:BB:CC:DD:EE:FF"]
        assert [d["address"] for d in table.advertisements()] == ["AA:BB:CC:DD:EE:FF"]

    def test_public_and_random_addresses_are_two_devices(self):
        table = DeviceTable()
        table.add("AA:BB:CC:DD:EE:FF", "random", 37, -50, advertising.ADV_IND)
        table.add("AA:BB:CC:DD:EE:FF", "public", 37, -55, advertising.ADV_IND)
        assert [d["address_type"] for d in table.rssi()] == ["random", "public"]

    def test_advertisement_merges_the_scan_response(self):
        table = DeviceTable()
        adv = _ad(0x01, b"\x06") + _ad(0x03, b"\x0f\x18") + _ad(0xFF, b"\x59\x00\x01")
        rsp = (_ad(0x09, b"DUT") + _ad(0x03, b"\x0f\x18\x0a\x18") + _ad(0x0A, b"\x04")
               + _ad(0xFF, b"\x59\x00\x01"))
        table.add("AA:BB:CC:DD:EE:FF", "random", 37, -50, advertising.ADV_IND, b"old")
        table.add("AA:BB:CC:DD:EE:FF", "random", 38, -52, advertising.ADV_IND, adv)
        table.add("AA:BB:CC:DD:EE:FF", "random", 38, -51, advertising.SCAN_RSP, rsp)
        assert table.advertisements() == [{
            "address": "AA:BB:CC:DD:EE:FF", "address_type": "random", "name": "DUT",
            "packets": 3, "rssi_mean": -51.0,
            "pdu_types": ["ADV_IND", "SCAN_RSP"], "connectable": True, "scannable": True,
            "flags": 6, "tx_power": 4, "appearance": None,
            "services": ["180F", "180A"],  # the repeated UUID once
            "service_data": [],
            "manufacturer_data": [{"company_id": 0x0059, "data": "01"}],
            "data": adv.hex(),  # the latest advertisement
            "scan_response": rsp.hex()}]

    @pytest.mark.parametrize("pdu_type, name, connectable, scannable", [
        (advertising.ADV_IND, "ADV_IND", True, True),
        (advertising.ADV_DIRECT_IND, "ADV_DIRECT_IND", True, False),
        (advertising.ADV_NONCONN_IND, "ADV_NONCONN_IND", False, False),
        (advertising.ADV_SCAN_IND, "ADV_SCAN_IND", False, True),
    ])
    def test_pdu_type_tells_connectable_and_scannable(self, pdu_type, name, connectable,
                                                     scannable):
        table = DeviceTable()
        table.add("AA:BB:CC:DD:EE:FF", "public", 37, -50, pdu_type)
        device, = table.advertisements()
        assert (device["pdu_types"], device["connectable"], device["scannable"]) == (
            [name], connectable, scannable)
        assert device["data"] == "" and device["scan_response"] is None

    def test_a_device_heard_only_in_a_scan_response(self):
        table = DeviceTable()
        table.add("AA:BB:CC:DD:EE:FF", "public", 37, -50, advertising.SCAN_RSP, _ad(0x09, b"X"))
        device, = table.advertisements()
        assert (device["name"], device["data"], device["pdu_types"]) == ("X", None, ["SCAN_RSP"])
        assert device["connectable"] is False and device["scan_response"] == "0209" + b"X".hex()


class TestCaptureJobs:

    def test_job_runs_reports_progress_and_stops(self, locks, tmp_path):
        drv = StubDriver(records=4)
        job = capture_jobs.start_job("sniffer1", drv, CaptureOptions(duration=60),
                                     tmp_path / "j.pcap")
        info = job.to_dict()
        assert info["state"] == "running"  # start returns once recording begins
        assert info["file"] == str(tmp_path / "j.pcap") and info["duration"] == 60.0
        assert capture_jobs.get_job(job.id) is job
        assert capture_jobs.latest_job(drv.identity) is job
        assert info["kind"] == "capture"
        assert ble_sniffer_net.request_stop(drv.identity) is True
        assert capture_jobs.wait_for(job, 5)
        info = job.to_dict()
        assert info["state"] == "done" and info["error"] is None
        assert info["result"]["stopped"] is True and info["result"]["packets"] == 4
        time.sleep(0.05)
        assert job.to_dict()["elapsed"] == info["elapsed"] == info["result"]["duration"]

    def test_busy_fails_the_start(self, locks, tmp_path):
        drv = StubDriver()
        with ble_sniffer_net.device_lock(drv.identity), \
                pytest.raises(BleSnifferBusyError) as info:
            capture_jobs.start_job("s", drv, CaptureOptions(duration=5), tmp_path / "j.pcap")
        assert str(info.value).count("[BleSniffer]") == 1
        assert capture_jobs.latest_job(drv.identity) is None

    @pytest.mark.parametrize("drv, match", [
        (StubDriver(port=None), "is not connected"),
        (StubDriver(fail_before="did not answer a version request"), "did not answer"),
    ])
    def test_a_sniffer_that_cannot_start_fails_the_start(self, locks, tmp_path, drv, match):
        with pytest.raises(BleSnifferBackendError, match=match) as info:
            capture_jobs.start_job("s", drv, CaptureOptions(duration=5), tmp_path / "j.pcap")
        assert str(info.value).count("[BleSniffer]") == 1
        assert not (tmp_path / "j.pcap").exists()

    def test_invalid_options_fail_the_start(self, locks, tmp_path):
        with pytest.raises(ValueError, match="only with follow"):
            capture_jobs.start_job("s", StubDriver(), CaptureOptions(only_advertising=True),
                                   tmp_path / "j.pcap")

    def test_a_device_lost_after_the_start_fails_the_job(self, locks, tmp_path):
        drv = StubDriver(records=3, lose=True)
        # The stub records and is lost before start_job looks, or just after.
        job = capture_jobs.start_job("s", drv, CaptureOptions(duration=5), tmp_path / "j.pcap")
        assert capture_jobs.wait_for(job, 5)
        info = job.to_dict()
        assert info["state"] == "failed" and info["error_kind"] == "backend"
        assert "The 3 packets recorded" in info["error"]
        assert info["file_saved"] is True and info["result"] is None

    def test_a_device_lost_before_start_job_looks_still_returns_the_job(
            self, locks, tmp_path, monkeypatch):
        # Force the order that used to raise: the capture records and fails
        # before start_job reads the state. _started does not wake start_job
        # here, so start_job only looks once the capture thread has failed.
        def started_without_waking(job, ctx):
            job._ctx = ctx
            job.state = "running"
        monkeypatch.setattr(capture_jobs.CaptureJob, "_started", started_without_waking)
        drv = StubDriver(records=3, lose=True)
        job = capture_jobs.start_job("s", drv, CaptureOptions(duration=5), tmp_path / "j.pcap")
        assert job._done.is_set()
        info = job.to_dict()
        assert info["state"] == "failed" and info["error_kind"] == "backend"
        assert "The 3 packets recorded" in info["error"]
        assert capture_jobs.get_job(job.id) is job

    def test_finished_jobs_are_trimmed(self, locks, tmp_path, monkeypatch):
        monkeypatch.setattr(capture_jobs, "_KEEP_JOBS", 2)
        drv = StubDriver(records=0)
        jobs = []
        for i in range(4):
            job = capture_jobs.start_job("s", drv, CaptureOptions(duration=30),
                                         tmp_path / f"j{i}.pcap")
            ble_sniffer_net.request_stop(drv.identity)
            assert capture_jobs.wait_for(job, 5)
            jobs.append(job)
        capture_jobs.start_job("s", StubDriver(records=0, lose=True), CaptureOptions(duration=1),
                               tmp_path / "trim.pcap")
        assert [capture_jobs.get_job(j.id) for j in jobs[:2]] == [None, None]
        assert capture_jobs.get_job(jobs[3].id) is jobs[3]

    def test_rssi_job_reports_progress_and_devices(self, locks):
        drv = ScanStubDriver(records=4)
        job = capture_jobs.start_scan_job("sniffer1", drv, ScanOptions(duration=60), kind="rssi")
        info = job.to_dict()
        assert info["state"] == "running" and info["kind"] == "rssi"
        assert info["file"] is None and info["packets"] == 4 and info["duration"] == 60.0
        assert capture_jobs.latest_job(drv.identity) is job
        assert ble_sniffer_net.request_stop(drv.identity) is True
        assert capture_jobs.wait_for(job, 5)
        info = job.to_dict()
        assert info["state"] == "done" and info["file_saved"] is False
        assert info["result"]["stopped"] is True and info["result"]["packets"] == 4
        assert info["result"]["devices"][0]["rssi_mean"] == -51.5

    def test_scan_job_reports_advertisements(self, locks):
        drv = ScanStubDriver(records=2)
        job = capture_jobs.start_scan_job("sniffer1", drv, ScanOptions(duration=60))
        assert (job.to_dict()["kind"], job.to_dict()["file"]) == ("scan", None)
        assert ble_sniffer_net.request_stop(drv.identity) is True
        assert capture_jobs.wait_for(job, 5)
        device, = job.to_dict()["result"]["devices"]
        assert device["connectable"] is True and "rssi_min" not in device

    def test_rssi_job_start_failures(self, locks):
        drv = ScanStubDriver()
        with ble_sniffer_net.device_lock(drv.identity), pytest.raises(BleSnifferBusyError):
            capture_jobs.start_scan_job("s", drv, ScanOptions(duration=5), kind="rssi")
        assert capture_jobs.latest_job(drv.identity) is None
        with pytest.raises(BleSnifferBackendError, match="cannot scan for devices or measure RSSI"):
            capture_jobs.start_scan_job("s", StubDriver(), ScanOptions(duration=5))
        with pytest.raises(ValueError, match="Invalid Bluetooth LE address"):
            capture_jobs.start_scan_job("s", drv, ScanOptions(address="AA:BB"))

    def test_an_rssi_job_lost_after_the_start_fails_without_a_file(self, locks):
        job = capture_jobs.start_scan_job("s", ScanStubDriver(records=3, lose=True),
                                          ScanOptions(duration=5), kind="rssi")
        assert capture_jobs.wait_for(job, 5)
        info = job.to_dict()
        assert info["state"] == "failed" and info["error_kind"] == "backend"
        assert "during the RSSI measurement" in info["error"]
        assert info["file_saved"] is False and info["result"] is None


class TestCaptureOptions:

    def test_defaults_are_valid(self):
        CaptureOptions().validate()

    @pytest.mark.parametrize("kwargs, match", [
        ({"duration": 0.5}, "duration must be between 1 and 86400"),
        ({"duration": 86401}, "duration must be between 1 and 86400"),
        ({"duration": None}, "duration must be a number"),
        ({"duration": True}, "duration must be a number"),
        ({"follow": 5}, "follow must be a string"),
        ({"follow_by_name": ["x"]}, "follow_by_name must be a string"),
        ({"rssi_cut_off": "-60"}, "whole number"),
        ({"follow": "AA:BB:CC:DD:EE"}, "Invalid Bluetooth LE address"),
        ({"follow": "AA:BB:CC:DD:EE:FF", "address_type": "static"}, "public or random"),
        ({"address_type": "public"}, "applies only to follow"),
        ({"follow": "AA:BB:CC:DD:EE:FF", "follow_by_name": "dut"}, "not both"),
        ({"follow_by_name": "  "}, "must not be empty"),
        ({"only_advertising": True}, "only with follow"),
        ({"follow_by_name": "dut", "coded": True}, "Coded PHY"),
        ({"rssi_cut_off": -5}, "between -255 and -10"),
        ({"rssi_cut_off": -300}, "between -255 and -10"),
    ])
    def test_rejects(self, kwargs, match):
        with pytest.raises(ValueError, match=match):
            CaptureOptions(**kwargs).validate()


class TestScanOptions:

    def test_defaults_are_valid(self):
        ScanOptions().validate()
        ScanOptions(duration=86400, address="aa-bb-cc-dd-ee-ff").validate()
        assert ScanOptions().hop_sequence == (37, 38, 39)

    @pytest.mark.parametrize("channels", [[38], (39, 37), [37, 38, 39]])
    def test_channels_are_the_hop_sequence(self, channels):
        options = ScanOptions(channels=channels)
        options.validate()
        assert options.hop_sequence == tuple(channels)

    @pytest.mark.parametrize("kwargs, match", [
        ({"duration": 0.5}, "between 1 and 86400"),
        ({"duration": True}, "duration must be a number"),
        ({"duration": "10"}, "duration must be a number"),
        ({"address": "AA:BB:CC"}, "Invalid Bluetooth LE address"),
        ({"address": 12}, "address must be a string"),
        ({"channels": []}, "one to three of 37, 38 and 39"),
        ({"channels": [36]}, "one to three of 37, 38 and 39"),
        ({"channels": [37, 37]}, "each given once"),
        ({"channels": 38}, "channels must be a list"),
        ({"channels": "38"}, "channels must be a list"),
        ({"channels": [True]}, "channels must be a list"),
        ({"channels": [38.0]}, "channels must be a list"),
    ])
    def test_rejects(self, kwargs, match):
        with pytest.raises(ValueError, match=match):
            ScanOptions(**kwargs).validate()


class TestProtocol:

    def test_slip_escapes_round_trip_across_split_feeds(self):
        frame = bytes((0x01, 0xAB, 0xBC, 0xCD, 0x02))
        encoded = nrf.slip_encode(frame)
        assert encoded == bytes.fromhex("ab01cdaccdbdcdce02bc")
        decoder = nrf.SlipDecoder()
        assert decoder.feed(b"\x55" + encoded[:4]) == []
        assert decoder.feed(encoded[4:]) == [frame]

    def test_slip_drops_a_frame_that_never_ends(self):
        decoder = nrf.SlipDecoder()
        assert decoder.feed(b"\xab" + b"\x01" * 2000 + b"\xbc") == []
        assert decoder.feed(nrf.slip_encode(b"ok")) == [b"ok"]

    def test_request_header_is_protocol_1(self):
        assert nrf.encode_request(0x1B, b"", 0x0102) == bytes.fromhex("ab0600010201" "1bbc")
        assert nrf.encode_request(0x07, b"\x03", 4) == bytes.fromhex("ab06010104000703bc")

    @pytest.mark.parametrize("raw, expected", [
        # Protocols 2 and 3 have a little-endian 2-byte payload length, as in
        # Wireshark's packet-nordic_ble.c; protocol 1 a header length byte.
        (bytes.fromhex("050003b9091c352e302e30"), (3, 0x1C, b"5.0.0")),
        (bytes.fromhex("050002b9091c352e302e30"), (2, 0x1C, b"5.0.0")),
        (bytes.fromhex("060501b9091c352e302e30"), (1, 0x1C, b"5.0.0")),
        (bytes.fromhex("050003b9091c352e"), None),  # payload cut short
        (bytes.fromhex("000009000002"), None),  # unknown protocol
        (b"\x00\x00", None),
    ])
    def test_parse_frame(self, raw, expected):
        frame = nrf.parse_frame(raw)
        assert (frame and (frame.version, frame.packet_id, frame.payload)) == expected

    def test_pcap_frame_matches_the_nordic_tool(self):
        assert nrf.pcap_frame(_parsed(_REAL_FRAME)) == _REAL_PCAP_FRAME

    def test_pcap_frame_on_coded_phy_keeps_the_coding_indicator(self):
        raw = _adv_event("11:22:33:44:55:66", coded=True)
        cut = nrf.pcap_frame(_parsed(raw))
        assert len(cut) == len(raw) - 1
        # Metadata (10), access address (4), CI (1), then the 2-byte header.
        assert cut[6 + 15:6 + 17] == raw[6 + 15:6 + 17]
        assert cut[6 + 17:] == raw[6 + 18:]

    def test_pcap_frame_leaves_other_frames_alone(self):
        version = bytes.fromhex("050003b9091c352e302e30")
        assert nrf.pcap_frame(_parsed(version)) == version

    def test_protocol_2_advertising_is_told_by_access_address(self):
        adv = _parsed(_adv_event("11:22:33:44:55:66")[:2] + b"\x02" + _adv_event(
            "11:22:33:44:55:66")[3:5] + b"\x06" + _adv_event("11:22:33:44:55:66")[6:])
        data = _parsed(_data_event())
        assert adv.version == 2 and adv.packet_id == 0x06
        assert nrf.is_advertising(adv)
        assert not nrf.is_advertising(data)
        assert nrf.firmware_timestamp_us(adv) is None

    @pytest.mark.parametrize("channels, payload", [
        ((37, 38, 39), "03252627"), ((38,), "01262525"), ((39, 37), "02272525"),
    ])
    def test_hop_payload_always_has_three_channel_bytes(self, channels, payload):
        assert nrf.hop_payload(channels) == bytes.fromhex(payload)

    def test_follow_payload_keeps_the_written_byte_order(self):
        # Checked on a bench dongle: the reversed order follows nothing.
        assert nrf.follow_payload("AA:BB:CC:DD:EE:FF", "public", 0x05) == \
            bytes.fromhex("aabbccddeeff000005")
        assert nrf.follow_payload("aa-bb-cc-dd-ee-ff", "random", 0) == \
            bytes.fromhex("aabbccddeeff010000")

    def test_adv_address_and_name(self):
        named = _parsed(_adv_event("11:22:33:44:55:66", name="DUT"))
        assert nrf.adv_address(named) == ("11:22:33:44:55:66", "random")
        assert nrf.adv_name(named) == "DUT"
        coded = _parsed(_adv_event("11:22:33:44:55:66", random=False, name="x", coded=True))
        assert nrf.adv_address(coded) == ("11:22:33:44:55:66", "public")
        assert nrf.adv_name(_parsed(_adv_event("11:22:33:44:55:66"))) is None
        bad_crc = _parsed(_adv_event("11:22:33:44:55:66", name="DUT", crc_ok=False))
        assert nrf.adv_name(bad_crc) is None and nrf.adv_address(bad_crc) is None
        assert nrf.adv_address(_parsed(_REAL_FRAME)) == ("45:83:A7:51:5E:C9", "random")
        assert nrf.adv_name(_parsed(_REAL_FRAME)) is None  # manufacturer data only
        assert nrf.adv_address(_parsed(_data_event())) is None

    def test_clock_follows_the_firmware_and_its_wrap(self, monkeypatch):
        monkeypatch.setattr(nrf, "time", SimpleNamespace(time=lambda: 100.0))
        clock = nrf._Clock()
        stamps = [clock.stamp(_parsed(_adv_event("11:22:33:44:55:66", ts_us=ts)))
                  for ts in (0xFFFFF000, 0xFFFFFFFF, 0x00000F00, 0x00000E00)]
        assert stamps[0] == 100.0
        assert stamps[1] == pytest.approx(100.0 + 0xFFF / 1e6)
        assert stamps[2] == pytest.approx(100.0 + (0x1000 + 0xF00) / 1e6)
        assert stamps[3] == pytest.approx(stamps[2] - 0x100 / 1e6)  # reordered, not a wrap

    @pytest.mark.parametrize("gap_s", [40 * 60, 75 * 60, 3 * 3600 + 17])
    def test_clock_keeps_a_long_quiet_gap(self, monkeypatch, gap_s):
        # A gap past half the 71.6 min wrap read as a step back, and a full
        # wrap vanished; the host clock now picks the wrap. The host clock
        # runs 0.2 s behind the firmware to show a small skew is absorbed.
        host = [100.0]
        monkeypatch.setattr(nrf, "time", SimpleNamespace(time=lambda: host[0]))
        clock = nrf._Clock()
        first_ts = 0x12345678
        assert clock.stamp(_parsed(_adv_event("11:22:33:44:55:66", ts_us=first_ts))) == 100.0
        host[0] = 100.0 + gap_s - 0.2
        ts = (first_ts + gap_s * 1_000_000) & 0xFFFFFFFF
        later = clock.stamp(_parsed(_adv_event("11:22:33:44:55:66", ts_us=ts)))
        assert later == pytest.approx(100.0 + gap_s)

    def test_open_serial_failure_is_a_backend_error(self, tmp_path):
        with pytest.raises(BleSnifferBackendError, match="Cannot open sniffer port"):
            nrf.open_serial(str(tmp_path / "ttyACM0"))

    def test_open_serial_busy_names_another_program(self, monkeypatch):
        busy = serial.SerialException(16, "could not open port: Device or resource busy")
        monkeypatch.setattr(nrf.serial, "Serial", MagicMock(side_effect=busy))
        with pytest.raises(BleSnifferBackendError, match="in use by another program"):
            nrf.open_serial("/dev/ttyACM1")


class TestHelpers:

    def test_serial_from_address(self):
        assert nrf.serial_from_address(_ADDRESS) == _SERIAL

    def test_address_without_serial(self):
        with pytest.raises(BleSnifferBackendError, match="no USB serial number"):
            nrf.serial_from_address("USB0::0x1915::0x522A::::INSTR")

    @pytest.mark.parametrize("interfaces, expected", [
        ({"ttyACM0": 0, "ttyACM1": 2}, "/dev/ttyACM1"),  # firmware 5.x: if00 and if02
        ({"ttyACM3": 0}, "/dev/ttyACM3"),                 # firmware 4.x: one interface
    ])
    def test_find_sniffer_tty_takes_the_highest_interface(self, tmp_path, monkeypatch,
                                                          interfaces, expected):
        for name in [*interfaces, "ttyACM7"]:
            (tmp_path / name).mkdir()
        idents = {f"/dev/{name}": {"vid": "1915", "pid": "522a", "serial": _SERIAL,
                                   "interface": number}
                  for name, number in interfaces.items()}
        # Another device's tty is never picked.
        idents["/dev/ttyACM7"] = {"vid": "1915", "pid": "522a", "serial": "OTHER",
                                  "interface": 5}
        monkeypatch.setattr(nrf, "_SYS_TTY", tmp_path)
        monkeypatch.setattr(nrf.serial_id, "identity_for_tty", idents.get)
        assert nrf.find_sniffer_tty(_SERIAL) == expected

    def test_find_sniffer_tty_without_the_sniffer(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nrf, "_SYS_TTY", tmp_path)
        assert nrf.find_sniffer_tty(_SERIAL) is None

    def test_count_pcap_packets_ignores_a_cut_record(self, tmp_path):
        path = tmp_path / "c.pcap"
        path.write_bytes(_pcap_bytes(2, truncated_tail=True))
        assert ble_sniffer_net.count_pcap_packets(path) == 2

    def test_count_pcap_packets_rejects_other_files(self, tmp_path):
        path = tmp_path / "c.pcap"
        path.write_bytes(b"not a pcap at all, just text....")
        with pytest.raises(BleSnifferBackendError, match="not a pcap file"):
            ble_sniffer_net.count_pcap_packets(path)

    def test_default_capture_path(self, tmp_path):
        path = ble_sniffer_net.default_capture_path(tmp_path, "my net")
        assert path.parent == tmp_path
        assert path.name.startswith("my_net-") and path.suffix == ".pcap"

    def test_delete_capture_stays_under_the_output_root(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        capture = tmp_path / "a.pcap"
        capture.write_bytes(b"x")
        assert ble_sniffer_net.delete_capture(capture) == capture.resolve()
        assert not capture.exists()
        with pytest.raises(ValueError, match="Only .pcap captures"):
            ble_sniffer_net.delete_capture(tmp_path.parent / "other.pcap")
        with pytest.raises(ValueError, match="Only .pcap captures"):
            ble_sniffer_net.delete_capture(tmp_path / "notes.txt")

    def test_lock_is_exclusive(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "_LOCK_DIR", tmp_path)
        assert not ble_sniffer_net.is_locked(_SERIAL)
        with ble_sniffer_net.device_lock(_SERIAL):
            assert ble_sniffer_net.is_locked(_SERIAL)
            with pytest.raises(BleSnifferBusyError, match="busy"), \
                    ble_sniffer_net.device_lock(_SERIAL):
                pass
        assert not ble_sniffer_net.is_locked(_SERIAL)


class TestCapture:

    def test_capture_records_packet_events_and_idles(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_REAL_FRAME, _adv_event("11:22:33:44:55:66")])
        out = tmp_path / "out" / "cap.pcap"
        result = driver.capture(CaptureOptions(duration=1.0), out)
        assert fw.ids()[:5] == [0xFE, 0x1B, 0x17, 0x07, 0x0C] and fw.ids()[-1] == 0xFE
        assert fw.payloads(0x17) == [bytes((3, 37, 38, 39))]
        assert fw.payloads(0x07) == [b"\x03"]  # scan responses and aux packets
        assert fw.payloads(0x0C) == [bytes(16)]
        assert 0x00 not in fw.ids()
        assert fw.closed
        records = _records(out)
        assert records[0][1] == b"\x00" + _REAL_PCAP_FRAME
        assert len(records) == result["packets"] > 0
        assert not out.with_name("cap.pcap.part").exists()
        assert result["file"] == str(out)
        assert result["bytes"] == out.stat().st_size
        assert result["port"] == "/dev/ttyACM9"
        assert result["firmware"] == "5.0.0"
        assert result["followed"] is None and result["follow_seen"] is None
        assert result["stopped"] is False
        assert result["duration"] >= 1.0

    def test_record_times_come_from_the_firmware_clock(self, firmware, driver, tmp_path):
        firmware(adverts=[_adv_event("11:22:33:44:55:66", ts_us=5_000_000),
                          _adv_event("11:22:33:44:55:66", ts_us=5_000_625)])
        out = tmp_path / "cap.pcap"
        driver.capture(CaptureOptions(duration=1.0), out)
        (t0, _), (t1, _) = _records(out)[:2]
        assert t1 - t0 == pytest.approx(625e-6, abs=2e-6)

    def test_follow_with_a_given_type_and_coded(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_REAL_FRAME])
        result = driver.capture(
            CaptureOptions(duration=1.0, follow="aa-bb-cc-dd-ee-ff", address_type="public",
                           only_advertising=True, coded=True),
            tmp_path / "cap.pcap")
        assert fw.payloads(0x07) == [b"\x07"]
        assert fw.payloads(0x00) == [bytes.fromhex("aabbccddeeff000005")]
        assert result["followed"] == "AA:BB:CC:DD:EE:FF"
        assert result["follow_seen"] is False

    def test_follow_takes_the_address_type_from_advertising(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_REAL_FRAME, _adv_event("11:22:33:44:55:66", random=False)])
        result = driver.capture(CaptureOptions(duration=1.0, follow="11:22:33:44:55:66"),
                                tmp_path / "cap.pcap")
        assert fw.payloads(0x00) == [bytes.fromhex("112233445566000000")]
        assert result["followed"] == "11:22:33:44:55:66"
        assert result["follow_seen"] is True

    def test_follow_of_a_device_never_heard(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_REAL_FRAME])
        result = driver.capture(CaptureOptions(duration=1.0, follow="11:22:33:44:55:66"),
                                tmp_path / "cap.pcap")
        assert 0x00 not in fw.ids()
        assert result["followed"] is None and result["follow_seen"] is False

    def test_follow_by_name_follows_once_the_name_is_seen(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_REAL_FRAME,
                               _adv_event("99:22:33:44:55:66", name="DUT", crc_ok=False),
                               _adv_event("11:22:33:44:55:66", name="DUT")])
        result = driver.capture(CaptureOptions(duration=1.0, follow_by_name="DUT"),
                                tmp_path / "cap.pcap")
        assert fw.payloads(0x00) == [bytes.fromhex("112233445566010000")]
        assert result["followed"] == "11:22:33:44:55:66"
        assert result["follow_seen"] is True

    def test_follow_by_name_without_that_name(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_adv_event("11:22:33:44:55:66", name="other")])
        result = driver.capture(CaptureOptions(duration=1.0, follow_by_name="DUT"),
                                tmp_path / "cap.pcap")
        assert 0x00 not in fw.ids()
        assert result["followed"] is None and result["follow_seen"] is False
        assert result["packets"] > 0

    def test_data_pdus_are_recorded_and_count_as_seen(self, firmware, driver, tmp_path):
        firmware(adverts=[_adv_event("11:22:33:44:55:66", rssi=-40), _data_event(rssi=-90)])
        out = tmp_path / "cap.pcap"
        result = driver.capture(CaptureOptions(duration=1.0, follow="11:22:33:44:55:66",
                                               address_type="random", rssi_cut_off=-60), out)
        ids = {record[1 + 5] for _, record in _records(out)}
        assert ids == {0x02, 0x06}  # the cut-off drops advertising only
        assert result["follow_seen"] is True

    def test_rssi_cut_off(self, firmware, driver, tmp_path):
        near = _adv_event("11:22:33:44:55:66", rssi=-40)
        firmware(adverts=[near, _adv_event("66:55:44:33:22:11", rssi=-80)])
        out = tmp_path / "cap.pcap"
        driver.capture(CaptureOptions(duration=1.0, rssi_cut_off=-60), out)
        records = [record for _, record in _records(out)]
        assert records and all(r == b"\x00" + nrf.pcap_frame(_parsed(near)) for r in records)

    def test_request_stop_ends_the_capture(self, firmware, driver, tmp_path):
        out = tmp_path / "cap.pcap"

        def stop_on_third(reads):
            if reads == 3:
                assert ble_sniffer_net.request_stop(_SERIAL) is True

        firmware(adverts=[_REAL_FRAME], on_scan_read=stop_on_third)
        result = driver.capture(CaptureOptions(duration=60.0), out)
        assert result["stopped"] is True
        assert result["duration"] < 1.0
        assert result["packets"] > 0
        assert ble_sniffer_net.request_stop(_SERIAL) is False

    def test_unplug_mid_capture_keeps_what_was_recorded(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[_REAL_FRAME], fail_after=4)
        out = tmp_path / "cap.pcap"
        with pytest.raises(BleSnifferBackendError,
                           match=r"stopped answering during the capture .*read failed.* "
                                 r"The \d+ packets recorded before that are in .*cap.pcap"):
            driver.capture(CaptureOptions(duration=10.0), out)
        assert ble_sniffer_net.count_pcap_packets(out) > 0
        assert not out.with_name("cap.pcap.part").exists()
        assert fw.closed
        assert not ble_sniffer_net.is_locked(_SERIAL)

    def test_unplug_before_any_packet_leaves_no_file(self, firmware, driver, tmp_path):
        firmware(adverts=[], fail_after=0)
        out = tmp_path / "cap.pcap"
        with pytest.raises(BleSnifferBackendError, match="stopped answering .*unplugged"):
            driver.capture(CaptureOptions(duration=10.0), out)
        assert list(tmp_path.iterdir()) == [tmp_path / "lager-ble-sniffer-C2E15977A9D11709.lock"]

    def test_unresponsive_sniffer_fails_and_leaves_out_alone(self, firmware, driver, tmp_path):
        fw = firmware(silent=True, adverts=[_REAL_FRAME])
        out = tmp_path / "cap.pcap"
        out.write_bytes(b"an earlier capture")
        with pytest.raises(BleSnifferBackendError, match="did not answer.*replug"):
            driver.capture(CaptureOptions(duration=1.0), out)
        assert fw.ids() == [0xFE, 0x1B]
        assert fw.closed
        assert out.read_bytes() == b"an earlier capture"
        assert not out.with_name("cap.pcap.part").exists()

    def test_unknown_protocol_is_reported(self, firmware, driver, tmp_path):
        firmware(version_frame=bytes.fromhex("0500040000" "1c352e302e30"))
        with pytest.raises(BleSnifferBackendError, match="speaks serial protocol 4"):
            driver.capture(CaptureOptions(duration=1.0), tmp_path / "cap.pcap")

    def test_missing_dongle(self, firmware, driver, tmp_path, monkeypatch):
        firmware()
        monkeypatch.setattr(nrf, "find_sniffer_tty", lambda serial: None)
        with pytest.raises(BleSnifferBackendError, match="is not on USB"):
            driver.capture(CaptureOptions(duration=1.0), tmp_path / "cap.pcap")

    def test_busy_dongle(self, firmware, driver, tmp_path):
        fw = firmware()
        with ble_sniffer_net.device_lock(_SERIAL), pytest.raises(BleSnifferBusyError):
            driver.capture(CaptureOptions(duration=1.0), tmp_path / "cap.pcap")
        assert fw.requests == []

    def test_status_does_not_open_the_port(self, driver, monkeypatch):
        monkeypatch.setattr(nrf, "open_serial", MagicMock(side_effect=AssertionError))
        assert driver.status() == {"serial": _SERIAL, "port": "/dev/ttyACM9",
                                   "present": True, "busy": False}


class TestRssi:

    def test_rssi_counts_good_advertising_per_device(self, firmware, driver, tmp_path):
        fw = firmware(adverts=[
            _adv_event("11:22:33:44:55:66", rssi=-40, name="DUT", channel=37),
            _adv_event("66:55:44:33:22:11", rssi=-80, random=False, channel=38),
            _adv_event("11:22:33:44:55:66", rssi=-44, channel=39),
            _data_event(rssi=-20),                                  # no sender address
            _adv_event("99:99:99:99:99:99", rssi=-30, crc_ok=False),  # address not trusted
        ])
        result = BleSnifferNet("sniffer1", driver).rssi(duration=1.0)
        # Scan responses only: no aux packets, no key and no follow request.
        assert fw.ids() == [0xFE, 0x1B, 0x17, 0x07, 0xFE]
        assert fw.payloads(0x17) == [bytes((3, 37, 38, 39))]
        assert fw.payloads(0x07) == [b"\x01"]
        assert fw.closed
        near, far = result["devices"]
        assert (near["address"], near["address_type"], near["name"]) == (
            "11:22:33:44:55:66", "random", "DUT")
        assert (near["rssi_min"], near["rssi_mean"], near["rssi_max"]) == (-44, -42.0, -40)
        assert [c["channel"] for c in near["channels"]] == [37, 39]
        assert [c["rssi_mean"] for c in near["channels"]] == [-40.0, -44.0]
        assert (far["address"], far["address_type"], far["name"]) == (
            "66:55:44:33:22:11", "public", None)
        assert far["rssi_mean"] == -80.0 and [c["channel"] for c in far["channels"]] == [38]
        assert result["packets"] == near["packets"] + far["packets"] > 0
        assert result["port"] == "/dev/ttyACM9" and result["firmware"] == "5.0.0"
        assert result["stopped"] is False and result["duration"] >= 1.0
        assert not ble_sniffer_net.is_locked(_SERIAL)
        assert list(tmp_path.iterdir()) == [tmp_path / f"lager-ble-sniffer-{_SERIAL}.lock"]

    def test_rssi_of_one_address(self, firmware, driver):
        firmware(adverts=[_adv_event("11:22:33:44:55:66", rssi=-40),
                          _adv_event("66:55:44:33:22:11", rssi=-80)])
        result = driver.measure_rssi(ScanOptions(duration=1.0, address="66-55-44-33-22-11"))
        assert [d["address"] for d in result["devices"]] == ["66:55:44:33:22:11"]
        assert result["packets"] == result["devices"][0]["packets"]

    def test_rssi_of_an_address_never_heard(self, firmware, driver):
        firmware(adverts=[_REAL_FRAME])
        result = driver.measure_rssi(ScanOptions(duration=1.0, address="11:22:33:44:55:66"))
        assert result["devices"] == [] and result["packets"] == 0

    def test_rssi_of_a_real_frame(self, firmware, driver):
        firmware(adverts=[_REAL_FRAME])
        device, = driver.measure_rssi(ScanOptions(duration=1.0))["devices"]
        # _REAL_FRAME's metadata: channel 0x25, RSSI byte 0x39.
        assert (device["address"], device["address_type"]) == ("45:83:A7:51:5E:C9", "random")
        assert device["rssi_min"] == device["rssi_max"] == -57
        assert [c["channel"] for c in device["channels"]] == [37]

    def test_request_stop_ends_the_measurement(self, firmware, driver):
        def stop_on_third(reads):
            if reads == 3:
                assert ble_sniffer_net.request_stop(_SERIAL) is True

        firmware(adverts=[_REAL_FRAME], on_scan_read=stop_on_third)
        result = driver.measure_rssi(ScanOptions(duration=60.0))
        assert result["stopped"] is True and result["duration"] < 1.0
        assert result["packets"] > 0

    def test_unplug_mid_measurement(self, firmware, driver):
        fw = firmware(adverts=[_REAL_FRAME], fail_after=4)
        with pytest.raises(BleSnifferBackendError,
                           match=r"stopped answering during the RSSI measurement .*read failed"):
            driver.measure_rssi(ScanOptions(duration=10.0))
        assert fw.closed
        assert not ble_sniffer_net.is_locked(_SERIAL)

    def test_unresponsive_sniffer(self, firmware, driver):
        fw = firmware(silent=True, adverts=[_REAL_FRAME])
        with pytest.raises(BleSnifferBackendError, match="did not answer.*replug"):
            driver.measure_rssi(ScanOptions(duration=1.0))
        assert fw.ids() == [0xFE, 0x1B]

    def test_busy_with_a_capture(self, firmware, driver):
        fw = firmware()
        with ble_sniffer_net.device_lock(_SERIAL), \
                pytest.raises(BleSnifferBusyError, match="capture, scan or RSSI measurement"):
            driver.measure_rssi(ScanOptions(duration=1.0))
        assert fw.requests == []


class TestScan:

    def test_scan_lists_each_advertiser_with_its_data(self, firmware, driver, tmp_path):
        services = _ad(0x03, b"\x0f\x18")
        fw = firmware(adverts=[
            _adv_event("11:22:33:44:55:66", rssi=-40, ad=bytes.fromhex("020106") + services),
            _adv_event("11:22:33:44:55:66", rssi=-44, pdu_type=0x4,
                       ad=_ad(0x09, b"DUT") + _ad(0xFF, b"\x59\x00\xaa")),
            _adv_event("66:55:44:33:22:11", rssi=-80, random=False, pdu_type=0x2, ad=b""),
            _adv_event("99:99:99:99:99:99", rssi=-30, crc_ok=False),  # address not trusted
            _data_event(rssi=-20),                                  # no sender address
        ])
        result = BleSnifferNet("sniffer1", driver).scan(duration=1.0)
        # The same requests as an RSSI measurement: scan responses, no key, no follow.
        assert fw.ids() == [0xFE, 0x1B, 0x17, 0x07, 0xFE]
        assert fw.payloads(0x07) == [b"\x01"]
        assert fw.closed
        near, far = result["devices"]
        assert near == {
            "address": "11:22:33:44:55:66", "address_type": "random", "name": "DUT",
            "packets": near["packets"], "rssi_mean": near["rssi_mean"],
            "pdu_types": ["ADV_IND", "SCAN_RSP"], "connectable": True, "scannable": True,
            "flags": 6, "tx_power": None, "appearance": None, "services": ["180F"],
            "service_data": [], "manufacturer_data": [{"company_id": 0x0059, "data": "aa"}],
            "data": "020106" + services.hex(), "scan_response": "0409445554" "04ff5900aa"}
        assert -44 <= near["rssi_mean"] <= -40
        assert (far["address"], far["address_type"], far["name"]) == (
            "66:55:44:33:22:11", "public", None)
        assert (far["pdu_types"], far["connectable"], far["data"]) == (
            ["ADV_NONCONN_IND"], False, "")
        assert result["packets"] == near["packets"] + far["packets"]
        assert result["port"] == "/dev/ttyACM9" and result["firmware"] == "5.0.0"
        assert result["stopped"] is False and result["duration"] >= 1.0
        assert list(tmp_path.iterdir()) == [tmp_path / f"lager-ble-sniffer-{_SERIAL}.lock"]

    def test_scan_of_a_real_frame(self, firmware, driver):
        firmware(adverts=[_REAL_FRAME])
        device, = driver.scan(ScanOptions(duration=1.0))["devices"]
        # _REAL_FRAME: a random-address ADV_NONCONN_IND with flags and Apple data.
        assert (device["address"], device["address_type"]) == ("45:83:A7:51:5E:C9", "random")
        assert (device["pdu_types"], device["connectable"], device["scannable"]) == (
            ["ADV_NONCONN_IND"], False, False)
        assert device["flags"] == 0x1A and device["rssi_mean"] == -57.0
        assert device["manufacturer_data"] == [
            {"company_id": 0x004C, "data": "160800466b0b77cf79a6"}]
        assert device["data"] == "02011a0dff4c00160800466b0b77cf79a6"

    def test_scan_and_rssi_on_chosen_channels(self, firmware, driver):
        fw = firmware(adverts=[_REAL_FRAME])
        driver.scan(ScanOptions(duration=1.0, channels=[38]))
        assert fw.payloads(0x17) == [bytes((1, 38, 37, 37))]
        fw = firmware(adverts=[_REAL_FRAME])
        BleSnifferNet("sniffer1", driver).rssi(duration=1.0, channels=(39, 37))
        assert fw.payloads(0x17) == [bytes((2, 39, 37, 37))]

    def test_scan_of_one_address_and_one_never_heard(self, firmware, driver):
        firmware(adverts=[_adv_event("11:22:33:44:55:66"), _adv_event("66:55:44:33:22:11")])
        result = driver.scan(ScanOptions(duration=1.0, address="66-55-44-33-22-11"))
        assert [d["address"] for d in result["devices"]] == ["66:55:44:33:22:11"]
        result = driver.scan(ScanOptions(duration=1.0, address="AA:AA:AA:AA:AA:AA"))
        assert result["devices"] == [] and result["packets"] == 0

    def test_unplug_mid_scan(self, firmware, driver):
        fw = firmware(adverts=[_REAL_FRAME], fail_after=4)
        with pytest.raises(BleSnifferBackendError,
                           match=r"stopped answering during the scan .*read failed"):
            driver.scan(ScanOptions(duration=10.0))
        assert fw.closed and not ble_sniffer_net.is_locked(_SERIAL)


class TestNet:

    def test_scan_and_rssi_defaults(self):
        drv = MagicMock()
        net = BleSnifferNet("sniffer1", drv)
        net.scan(channels=[38])
        net.rssi(address="AA:BB:CC:DD:EE:FF")
        drv.scan.assert_called_once_with(ScanOptions(duration=5.0, channels=[38]))
        drv.measure_rssi.assert_called_once_with(
            ScanOptions(duration=10.0, address="AA:BB:CC:DD:EE:FF"))

    def test_role_and_routing(self):
        assert NetType.from_role("ble-sniffer") is NetType.BleSniffer
        net = dispatcher.make_net("sniffer1", _SAVED[0])
        assert isinstance(net, BleSnifferNet)

    def test_unsupported_instrument(self):
        with pytest.raises(BleSnifferBackendError, match="Unsupported"):
            dispatcher.make_net("x", {"instrument": "Other", "address": _ADDRESS})

    def test_record_without_address(self):
        with pytest.raises(BleSnifferBackendError, match="no device address"):
            dispatcher.make_net("x", {"instrument": "Nordic_nRF_Sniffer"})

    def test_capture_defaults_to_the_run_output_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LAGER_OUTPUT_DIR", str(tmp_path))
        drv = MagicMock()
        drv.capture.return_value = {"packets": 0}
        BleSnifferNet("sniffer1", drv).capture(duration=2, follow_by_name="DUT")
        options, out = drv.capture.call_args.args
        assert options == CaptureOptions(duration=2, follow_by_name="DUT")
        assert out.parent == tmp_path and out.suffix == ".pcap"

    def test_capture_validates_before_the_driver(self):
        drv = MagicMock()
        with pytest.raises(ValueError):
            BleSnifferNet("sniffer1", drv).capture(duration=0)
        drv.capture.assert_not_called()

    def test_catalog_entry(self):
        assert SUPPORTED_USB["Nordic_nRF_Sniffer"] == {
            "vid": "1915", "pid": "522a", "net_type": ["ble-sniffer"]}
        assert CHANNEL_MAPS["Nordic_nRF_Sniffer"] == {"ble-sniffer": ["0"]}


@pytest.fixture
def post():
    app = Flask(__name__)
    net_command.register_net_command_routes(app)
    client = app.test_client()

    def _post(action, params=None, drv=None):
        drv = MagicMock() if drv is None else drv
        body = {"netname": "sniffer1", "action": action, "params": params or {}}
        with patch("lager.http_handlers.net_command.Net") as net_cls, \
                patch.object(dispatcher, "make_driver", return_value=drv):
            net_cls.get_local_nets.return_value = _SAVED
            resp = client.post("/net/command", json=body)
        return resp, drv

    return _post


class TestNetCommand:

    def test_start_then_job_then_stop(self, post, locks, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        drv = StubDriver(records=2)
        resp, _ = post("start", {"duration": 60, "follow": "AA:BB:CC:DD:EE:FF",
                                 "address_type": "public", "rssi_cut_off": -70}, drv)
        assert resp.status_code == 200, resp.get_json()
        started = resp.get_json()["value"]
        assert started["state"] == "running"
        assert started["duration"] == 60.0
        assert pathlib.Path(started["file"]).parent == tmp_path
        resp, _ = post("job", {"job": started["job"]})
        assert resp.get_json()["value"]["state"] == "running"
        resp, _ = post("stop", drv=drv)
        assert resp.get_json()["value"] == {"stopped": True, "file": started["file"],
                                            "job": started["job"]}
        assert capture_jobs.wait_for(capture_jobs.get_job(started["job"]), 5)
        resp, _ = post("job", {"job": started["job"]})
        done = resp.get_json()["value"]
        assert done["state"] == "done" and done["result"]["stopped"] is True
        assert resp.get_json()["message"].startswith(f"Capture {started['job']} done: 2 packet")

    def test_rssi_then_job_then_stop(self, post, locks):
        drv = ScanStubDriver(records=2)
        resp, _ = post("rssi", {"duration": 60, "address": "AA:BB:CC:DD:EE:FF"}, drv)
        assert resp.status_code == 200, resp.get_json()
        started = resp.get_json()["value"]
        assert (started["kind"], started["state"], started["file"]) == ("rssi", "running", None)
        assert resp.get_json()["message"] == (
            f"RSSI measurement {started['job']} started for 60 s")
        resp, _ = post("job", {"job": started["job"]})
        assert resp.get_json()["message"].startswith(
            f"RSSI measurement {started['job']} running: 2 packet")
        status = post("status", drv=drv)[0].get_json()
        assert status["message"] == "Sniffer on /dev/stub0, busy with an RSSI measurement"
        resp, _ = post("stop", drv=drv)
        assert resp.get_json()["message"] == (
            f"Stopping the RSSI measurement on sniffer {drv.identity}")
        assert resp.get_json()["value"] == {"stopped": True, "file": None,
                                            "job": started["job"]}
        assert capture_jobs.wait_for(capture_jobs.get_job(started["job"]), 5)
        done = post("job", {"job": started["job"]})[0].get_json()["value"]
        assert done["state"] == "done" and done["result"]["stopped"] is True
        assert done["result"]["devices"][0]["address"] == "AA:BB:CC:DD:EE:FF"
        status = post("status", drv=drv)[0].get_json()
        assert status["message"] == "Sniffer on /dev/stub0, idle"

    def test_scan_then_status_then_stop(self, post, locks):
        drv = ScanStubDriver(records=2)
        resp, _ = post("scan", {}, drv)
        assert resp.status_code == 200, resp.get_json()
        started = resp.get_json()["value"]
        assert (started["kind"], started["state"], started["file"]) == ("scan", "running", None)
        # A scan defaults to 5 s, an RSSI measurement to 10 s.
        assert resp.get_json()["message"] == f"Scan {started['job']} started for 5 s"
        resp, _ = post("job", {"job": started["job"]})
        assert resp.get_json()["message"].startswith(f"Scan {started['job']} running: 2 packet")
        status = post("status", drv=drv)[0].get_json()
        assert status["message"] == "Sniffer on /dev/stub0, busy with a scan"
        resp, _ = post("stop", drv=drv)
        assert resp.get_json()["message"] == f"Stopping the scan on sniffer {drv.identity}"
        assert capture_jobs.wait_for(capture_jobs.get_job(started["job"]), 5)
        done = post("job", {"job": started["job"]})[0].get_json()["value"]
        assert done["state"] == "done" and done["result"]["stopped"] is True
        assert done["result"]["devices"][0]["pdu_types"] == ["ADV_IND"]

    def test_rssi_defaults_to_ten_seconds(self, post, locks):
        drv = ScanStubDriver(records=0)
        resp, _ = post("rssi", {}, drv)
        started = resp.get_json()["value"]
        assert resp.get_json()["message"] == (
            f"RSSI measurement {started['job']} started for 10 s")
        assert drv.options.channels is None
        ble_sniffer_net.request_stop(drv.identity)
        assert capture_jobs.wait_for(capture_jobs.get_job(started["job"]), 5)

    def test_channels_reach_the_driver(self, post, locks):
        drv = ScanStubDriver(records=0)
        resp, _ = post("scan", {"channels": [39, 37]}, drv)
        assert resp.status_code == 200, resp.get_json()
        assert drv.options.hop_sequence == (39, 37)
        ble_sniffer_net.request_stop(drv.identity)
        assert capture_jobs.wait_for(capture_jobs.get_job(resp.get_json()["value"]["job"]), 5)

    @pytest.mark.parametrize("channels, message", [
        ([40], "one to three of 37, 38 and 39"),
        ("37", "channels must be a list"),
        ([], "one to three of 37, 38 and 39"),
    ])
    def test_bad_channels_are_400(self, post, channels, message):
        drv = MagicMock(spec=ScanStubDriver)
        resp, _ = post("rssi", {"channels": channels}, drv)
        assert resp.status_code == 400, resp.get_json()
        assert message in resp.get_json()["error"]
        drv.measure_rssi.assert_not_called()

    def test_scan_bad_address_is_400(self, post):
        drv = MagicMock(spec=ScanStubDriver)
        resp, _ = post("scan", {"address": "AA:BB"}, drv)
        assert resp.status_code == 400
        assert "Invalid Bluetooth LE address" in resp.get_json()["error"]
        drv.scan.assert_not_called()

    @pytest.mark.parametrize("params, message", [
        ({"duration": 0}, "between 1 and 86400"),
        ({"duration": "5"}, "duration must be a number"),
        ({"address": "AA:BB"}, "Invalid Bluetooth LE address"),
        ({"address": 12}, "address must be a string"),
    ])
    def test_rssi_bad_options_are_400(self, post, params, message):
        drv = MagicMock(spec=ScanStubDriver)
        resp, _ = post("rssi", params, drv)
        assert resp.status_code == 400, resp.get_json()
        assert message in resp.get_json()["error"]
        drv.measure_rssi.assert_not_called()

    def test_rssi_busy_is_409_and_unsupported_is_502(self, post, locks):
        drv = ScanStubDriver()
        with ble_sniffer_net.device_lock(drv.identity):
            resp, _ = post("rssi", {"duration": 2}, drv)
        assert resp.status_code == 409
        resp, _ = post("rssi", {"duration": 2}, StubDriver())
        assert resp.status_code == 502
        assert "cannot scan for devices" in resp.get_json()["error"]

    @pytest.mark.parametrize("params, message", [
        ({}, "job (the ID 'start' returned) is required"),
        ({"job": "nope"}, "No capture job nope"),
    ])
    def test_job_errors_are_400(self, post, params, message):
        resp, _ = post("job", params)
        assert resp.status_code == 400
        assert message in resp.get_json()["error"]

    def test_bad_option_is_400_without_touching_the_sniffer(self, post):
        drv = MagicMock(spec=StubDriver)
        resp, _ = post("start", {"only_advertising": True}, drv)
        assert resp.status_code == 400
        assert "only with follow" in resp.get_json()["error"]
        drv.capture.assert_not_called()

    @pytest.mark.parametrize("params, message", [
        ({"duration": None}, "duration must be a number"),
        ({"duration": [5]}, "duration must be a number"),
        ({"duration": 86401}, "between 1 and 86400"),
        ({"rssi_cut_off": "-60"}, "whole number"),
        ({"follow": 12}, "follow must be a string"),
        ({"follow_by_name": {"a": 1}}, "follow_by_name must be a string"),
    ])
    def test_wrong_types_and_ranges_are_400(self, post, params, message):
        drv = MagicMock(spec=StubDriver)
        resp, _ = post("start", params, drv)
        assert resp.status_code == 400, resp.get_json()
        assert message in resp.get_json()["error"]
        drv.capture.assert_not_called()

    def test_start_prunes_old_files_first(self, post, locks, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        old, new, other = tmp_path / "old.pcap", tmp_path / "new.pcap.part", tmp_path / "x.txt"
        for path in (old, new, other):
            path.write_bytes(b"x")
        day_ago = os.path.getmtime(old) - ble_sniffer_net.KEEP_CAPTURES_S - 1
        os.utime(old, (day_ago, day_ago))
        os.utime(other, (day_ago, day_ago))
        drv = StubDriver(records=0, lose=True)
        resp, _ = post("start", {"duration": 1}, drv)
        assert resp.status_code in (200, 502)
        assert not old.exists() and new.exists() and other.exists()

    def test_stop_without_a_capture(self, post):
        resp, _ = post("stop", drv=StubDriver())
        assert resp.status_code == 200
        assert resp.get_json()["value"] == {"stopped": False, "file": None, "job": None}

    def test_busy_is_409(self, post, locks, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        drv = StubDriver()
        with ble_sniffer_net.device_lock(drv.identity):
            resp, _ = post("start", {"duration": 2}, drv)
        assert resp.status_code == 409
        assert "busy" in resp.get_json()["error"]

    def test_backend_failure_is_502(self, post, locks, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        resp, _ = post("start", {"duration": 2}, StubDriver(port=None))
        assert resp.status_code == 502
        assert "is not connected" in resp.get_json()["error"]

    def test_status_reports_the_latest_job(self, post, locks, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        drv = StubDriver(records=1)
        resp, _ = post("status", drv=drv)
        assert resp.get_json()["value"]["job"] is None
        started = post("start", {"duration": 30}, drv)[0].get_json()["value"]
        status = post("status", drv=drv)[0].get_json()
        assert status["value"]["job"]["job"] == started["job"]
        assert status["message"] == "Sniffer on /dev/stub0, busy with a capture"
        ble_sniffer_net.request_stop(drv.identity)
        assert capture_jobs.wait_for(capture_jobs.get_job(started["job"]), 5)

    @pytest.mark.parametrize("status, message", [
        ({"serial": "S", "port": None, "present": False, "busy": False},
         "Sniffer S not found on USB"),
        ({"serial": "S", "port": "/dev/ttyACM0", "present": True, "busy": True},
         "Sniffer on /dev/ttyACM0, busy with a capture"),
        ({"serial": "S", "port": "/dev/ttyACM0", "present": True, "busy": False},
         "Sniffer on /dev/ttyACM0, idle"),
    ])
    def test_status(self, post, status, message):
        drv = MagicMock()
        drv.status.return_value = dict(status)
        resp, _ = post("status", drv=drv)
        assert resp.status_code == 200
        assert resp.get_json()["message"] == message

    def test_delete(self, post, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path)
        capture = tmp_path / "s.pcap"
        capture.write_bytes(b"x")
        resp, _ = post("delete", {"file": str(capture)})
        assert resp.status_code == 200
        assert resp.get_json()["value"]["deleted"] is True
        resp, _ = post("delete", {"file": str(capture)})
        assert resp.get_json()["value"]["deleted"] is False

    def test_delete_outside_the_output_root_is_400(self, post, tmp_path, monkeypatch):
        monkeypatch.setattr(ble_sniffer_net, "OUTPUT_ROOT", tmp_path / "root")
        resp, _ = post("delete", {"file": os.fspath(tmp_path / "x.pcap")})
        assert resp.status_code == 400

    def test_unknown_action(self, post):
        resp, _ = post("stream")
        assert resp.status_code == 400
        assert "Unknown action 'stream'" in resp.get_json()["error"]
