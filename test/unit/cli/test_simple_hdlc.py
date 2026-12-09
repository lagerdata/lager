# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""cli.simple_hdlc: the CRC-16/CCITT-FALSE checksum and the HDLC framing.

The expected CRC values were computed with the PyCRC ``CRCCCITT("FFFF")``
implementation that this module used before it switched to
``binascii.crc_hqx``, so these tests pin the existing wire format.
"""

import pytest

from cli.simple_hdlc import HDLC, calcCRC


@pytest.mark.parametrize("data, expected", [
    (b"", 0xFFFF),
    (b"123456789", 0x29B1),  # the published CRC-16/CCITT-FALSE check value
    (b"\x7e\x7d\x00\xff", 0xE046),
    (b"lager", 0x186C),
    (bytes(range(32)), 0x23B3),
])
def test_calc_crc_matches_previous_implementation(data, expected):
    assert calcCRC(data) == bytearray(expected.to_bytes(2, "big"))


def test_calc_crc_accepts_bytearray_and_int_list():
    assert calcCRC(bytearray(b"lager")) == calcCRC(b"lager")
    assert calcCRC(list(b"lager")) == calcCRC(b"lager")


def _decode(encoded):
    frames, errors = [], []
    hdlc = HDLC()
    hdlc.frame_callback = frames.append
    hdlc.error_callback = errors.append
    for byte in encoded:
        hdlc._readByte(byte)
    return frames, errors


@pytest.mark.parametrize("payload", [b"lager", b"\x7e\x7d\x7e", bytes(range(256))])
def test_encode_then_decode_round_trips(payload):
    frames, errors = _decode(HDLC._encode(payload))
    assert frames == [payload]
    assert errors == []


def test_encode_escapes_flag_and_escape_bytes():
    encoded = HDLC._encode(b"\x7e\x7d")
    assert encoded[0] == 0x7E and encoded[-1] == 0x7E
    assert 0x7E not in encoded[1:-1]
    assert encoded[1:5] == b"\x7d\x5e\x7d\x5d"


def test_crc_bytes_are_escaped_like_payload_bytes():
    # CRC of b"\x22\x00" is 0x7D8B: its first byte is the escape byte, so it
    # must go on the wire as 7D 5D or the decoder reads a corrupted CRC.
    assert calcCRC(b"\x22\x00") == bytearray(b"\x7d\x8b")
    encoded = HDLC._encode(b"\x22\x00")
    assert encoded == b"\x7e\x22\x00\x7d\x5d\x8b\x7e"
    assert _decode(encoded) == ([b"\x22\x00"], [])


def test_bytes_before_the_opening_flag_are_ignored():
    frames, errors = _decode(b"\x01\x02noise" + HDLC._encode(b"lager"))
    assert frames == [b"lager"]
    assert errors == []


def test_repeated_flags_are_idle_fill_not_empty_frames():
    encoded = b"\x7e\x7e\x7e" + HDLC._encode(b"lager") + HDLC._encode(b"box")
    frames, errors = _decode(encoded)
    assert frames == [b"lager", b"box"]
    assert errors == []


def test_corrupted_crc_reports_an_error_frame():
    encoded = bytearray(HDLC._encode(b"lager"))
    encoded[-2] ^= 0x01  # flip one bit of the last CRC byte (0x6C, not escaped)
    frames, errors = _decode(bytes(encoded))
    assert frames == []
    assert errors == [b"lager"]


# The reader half was removed in #531. It was not merely unused: HDLC.__init__
# never set `self.serial` or `self.reader`, and `self._readBytes` does not
# exist (the method is `_readByte`), so all three names would have raised
# AttributeError on any call. There was no `startReader` to populate them and
# `self.running` was only ever set False, so the loop could not even enter.
# Nothing called either method and no test covered them.

def test_the_unusable_reader_half_is_gone():
    for name in ("_receiveLoop", "stopReader"):
        assert not hasattr(HDLC, name), f"{name} came back"


def test_the_module_pulls_in_nothing_it_does_not_use():
    """`time` and `threading.Thread` existed only for that dead loop."""
    import cli.simple_hdlc as mod
    assert not hasattr(mod, "Thread")
    assert not hasattr(mod, "time")
