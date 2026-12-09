# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for two small CLI value helpers that had no direct test.

* `_parse_fill_byte` (cli/commands/communication/spi.py), the parser behind
  `lager spi ... read/transfer --fill`: hex only with a `0x` prefix, decimal
  otherwise, so `10` is ten and not sixteen, and anything else is a
  `click.BadParameter`.
* `_format_erase_range` (cli/commands/development/debug/commands.py), the
  `0xSTART-0xEND (size)` text printed after `Erase complete:`: the end address
  is inclusive, and the size is named in MiB, KiB or bytes, whichever unit
  divides it exactly.
"""

from __future__ import annotations

import importlib
import os
import sys

import click
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

spi_mod = importlib.import_module("cli.commands.communication.spi")
debug_mod = importlib.import_module("cli.commands.development.debug.commands")


class TestParseFillByte:
    @pytest.mark.parametrize("text, expected", [
        ("0xff", 0xFF),
        ("0xFF", 0xFF),
        ("0X0a", 0x0A),
        ("  0x00  ", 0x00),
        ("255", 255),
        ("10", 10),
        ("0", 0),
    ])
    def test_accepts(self, text, expected):
        assert spi_mod._parse_fill_byte(text) == expected

    def test_decimal_is_not_read_as_hex(self):
        # "10" without a prefix is ten; "0x10" is sixteen.
        assert spi_mod._parse_fill_byte("10") != spi_mod._parse_fill_byte("0x10")
        assert spi_mod._parse_fill_byte("0x10") == 16

    @pytest.mark.parametrize("text", ["ff", "-1", "", "0x", "0xzz", "1.5", "abc"])
    def test_rejects(self, text):
        with pytest.raises(click.BadParameter) as excinfo:
            spi_mod._parse_fill_byte(text)
        assert "Invalid fill value" in str(excinfo.value)


class TestFormatEraseRange:
    def test_mib_range_end_is_inclusive(self):
        assert debug_mod._format_erase_range(0x16000000, 2 << 20) == \
            "0x16000000-0x161FFFFF (2 MiB)"

    def test_kib_range(self):
        assert debug_mod._format_erase_range(0x1000, 4096) == \
            "0x00001000-0x00001FFF (4 KiB)"

    def test_byte_range(self):
        assert debug_mod._format_erase_range(0, 100) == \
            "0x00000000-0x00000063 (100 bytes)"

    def test_one_byte_range_starts_and_ends_on_the_same_address(self):
        assert debug_mod._format_erase_range(0x20, 1) == \
            "0x00000020-0x00000020 (1 bytes)"

    def test_size_not_a_whole_mib_falls_back_to_kib(self):
        assert debug_mod._format_erase_range(0, (1 << 20) + 1024) == \
            "0x00000000-0x001003FF (1025 KiB)"
