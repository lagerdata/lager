# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""BlufiClient receive-side framing: the 8-bit read sequence and what a
frame that fails its checksum does to the reassembly buffer.

Frames are built here the way the device builds them (type, frame
control, sequence, length, data, little-endian CRC16 over sequence,
length and data), and fed straight to ``parseNotification``. No BLE
transport is involved.
"""

import logging
import struct

import pytest
from lager.blufi.constants import DATA
from lager.blufi.framectrl import FrameCtrlData, getTypeValue
from lager.blufi.security.crc import BlufiCRC

CUSTOM = getTypeValue(DATA.PACKAGE_VALUE, DATA.SUBTYPE_CUSTOM_DATA)


def _frame(seq, data, *, frag=False, checksum=True, corrupt=False):
    fctl = FrameCtrlData.getFrameCTRLValue(False, checksum, 1, False, frag)
    out = bytearray([CUSTOM, fctl, seq & 0xFF, len(data)]) + bytes(data)
    if checksum:
        crc = BlufiCRC.calcCRC(0, struct.pack("<BB", seq & 0xFF, len(data)))
        crc = BlufiCRC.calcCRC(crc, data)
        if corrupt:
            crc ^= 0xFFFF
        out += struct.pack("<H", crc)
    return bytes(out)


def _frag(seq, total_len, chunk, **kw):
    return _frame(seq, struct.pack("<H", total_len) + chunk, frag=True, **kw)


@pytest.fixture
def client():
    from lager.blufi.client import BlufiClient
    c = BlufiClient()
    received = []
    c.onCustomData = lambda data: received.append(bytes(data))
    c.received = received
    yield c
    import atexit
    atexit.unregister(c._cleanup)
    c._bleak_loop.call_soon_threadsafe(c._bleak_loop.stop)


class TestReadSequenceWraps:
    def test_no_sequence_error_after_256_frames(self, client, caplog):
        caplog.set_level(logging.ERROR, logger="blufi")
        for i in range(300):
            client.parseNotification(_frame(i, b"x"))
        assert len(client.received) == 300
        errors = [r for r in caplog.records if "mReadSequence" in r.getMessage()]
        assert errors == []

    def test_sequence_255_is_followed_by_0(self, client, caplog):
        caplog.set_level(logging.ERROR, logger="blufi")
        client.mReadSequence = 255
        client.parseNotification(_frame(0, b"x"))
        assert not [r for r in caplog.records if "mReadSequence" in r.getMessage()]

    def test_real_gap_still_logged(self, client, caplog):
        caplog.set_level(logging.ERROR, logger="blufi")
        client.parseNotification(_frame(0, b"x"))
        client.parseNotification(_frame(2, b"y"))
        assert [r for r in caplog.records if "mReadSequence" in r.getMessage()]


class TestChecksumFailureDropsMessage:
    def test_bad_middle_fragment_drops_whole_message(self, client):
        client.parseNotification(_frag(0, 6, b"AB"))
        client.parseNotification(_frag(1, 4, b"CD", corrupt=True))
        client.parseNotification(_frame(2, b"EF"))
        # The message lost a fragment; nothing truncated is delivered.
        assert client.received == []

    def test_next_message_after_dropped_one_is_clean(self, client):
        client.parseNotification(_frag(0, 6, b"AB"))
        client.parseNotification(_frag(1, 4, b"CD", corrupt=True))
        client.parseNotification(_frame(2, b"EF"))
        client.parseNotification(_frame(3, b"hello"))
        assert client.received == [b"hello"]

    def test_bad_final_fragment_does_not_leak_into_next_message(self, client):
        client.parseNotification(_frag(0, 4, b"AB"))
        client.parseNotification(_frame(1, b"CD", corrupt=True))
        client.parseNotification(_frame(2, b"hello"))
        assert client.received == [b"hello"]

    def test_bad_single_frame_then_good_frame(self, client):
        client.parseNotification(_frame(0, b"bad", corrupt=True))
        client.parseNotification(_frame(1, b"good"))
        assert client.received == [b"good"]

    def test_fragmented_message_reassembles(self, client):
        client.parseNotification(_frag(0, 6, b"AB"))
        client.parseNotification(_frag(1, 4, b"CD"))
        client.parseNotification(_frame(2, b"EF"))
        assert client.received == [b"ABCDEF"]
