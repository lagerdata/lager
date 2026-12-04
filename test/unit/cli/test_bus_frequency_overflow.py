# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager i2c` / `lager spi` refuse an infinite `--frequency` as a usage error.

`float()` accepts "inf" and "1e400", and `int(inf)` raises OverflowError, not
the ValueError the parser caught, so the command ended in a traceback with
exit code 1 instead of a "Invalid frequency" message with exit code 2.
"""

import pytest


@pytest.fixture
def bus(fake_box):
    fake_box.net("i2c1", "i2c").net("spi1", "spi")
    return fake_box


@pytest.mark.parametrize("freq", ["inf", "-inf", "1e400", "infk"])
@pytest.mark.parametrize("cmd", [("i2c", "i2c1", "config"),
                                 ("i2c", "i2c1", "read", "2", "--address", "0x48"),
                                 ("spi", "spi1", "read", "4")])
def test_infinite_frequency_is_refused_before_the_box(lager, bus, cmd, freq):
    result = lager(*cmd, "--frequency", freq)
    assert result.exit_code == 2, result.output
    assert "Invalid frequency" in result.output
    assert not isinstance(result.exception, OverflowError)
    assert bus.posts == []
