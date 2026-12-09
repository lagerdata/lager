#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Count and index arguments that must refuse a negative value.

`lager spi read` and `lager spi transfer` took NUM_WORDS as a plain int, so
`lager spi NET read -- -1` sent a negative word count to the box. For
`transfer` the box pads or truncates the data to NUM_WORDS with a slice, so a
negative count silently dropped words from the end of the data instead of
failing. The I2C commands already use IntRange(min=0).

`lager debug NET gdbserver --rtt-channel` was a plain int too. The box streams
RTT from port `rtt_port_base + channel`, and each probe slot owns two
consecutive RTT ports, so a negative channel on a second probe pointed at the
first probe's RTT port instead of failing.
"""

from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

spi_mod = importlib.import_module("cli.commands.communication.spi")
debug_mod = importlib.import_module("cli.commands.development.debug.commands")


def _invoke(command, args):
    post = MagicMock(return_value={"value": [0xAA], "word_size": 8})
    with patch.object(spi_mod, "_resolve_box_with_name", return_value=("10.0.0.1", "box")), \
            patch.object(spi_mod, "post_net_command", post):
        result = CliRunner().invoke(
            command, args, obj=SimpleNamespace(netname="spi1"),
        )
    return result, post


@pytest.mark.parametrize("command, extra", [
    (spi_mod.read, []),
    (spi_mod.transfer, ["--data", "0x9f01"]),
])
def test_negative_num_words_is_a_usage_error(command, extra):
    result, post = _invoke(command, extra + ["--", "-1"])
    assert result.exit_code == 2, result.output
    post.assert_not_called()


@pytest.mark.parametrize("command, extra", [
    (spi_mod.read, []),
    (spi_mod.transfer, ["--data", "0x9f"]),
])
@pytest.mark.parametrize("count", [0, 4])
def test_non_negative_num_words_reaches_the_box(command, extra, count):
    result, post = _invoke(command, extra + [str(count)])
    assert result.exit_code == 0, result.output
    post.assert_called_once()
    assert post.call_args.kwargs["n_words"] == count


class _Stop(Exception):
    """Raised by the patched box lookup: option parsing got past --rtt-channel."""


def _invoke_gdbserver(channel):
    resolve = MagicMock(side_effect=_Stop)
    with patch.object(debug_mod, "_resolve_box_with_username", resolve):
        result = CliRunner().invoke(
            debug_mod.gdbserver, ["--rtt", "--rtt-channel", channel],
            obj=SimpleNamespace(net_name="debug1"),
        )
    return result, resolve


def test_gdbserver_negative_rtt_channel_is_a_usage_error():
    result, resolve = _invoke_gdbserver("-1")
    assert result.exit_code == 2, result.output
    resolve.assert_not_called()


@pytest.mark.parametrize("channel", ["0", "1"])
def test_gdbserver_non_negative_rtt_channel_is_accepted(channel):
    result, resolve = _invoke_gdbserver(channel)
    assert isinstance(result.exception, _Stop), result.output
    resolve.assert_called_once()
