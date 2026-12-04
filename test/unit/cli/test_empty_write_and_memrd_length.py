#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Input checks that must stop a command before anything reaches the box.

`lager i2c write` parsed DATA of `0x` (or an empty --data-file) to an empty
byte list and sent a zero-length write; with no data at all it exited 1, not
the usage exit code 2. `lager debug memrd` sent a LENGTH of 0 or a negative
number to the box unchecked.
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

i2c_mod = importlib.import_module("cli.commands.communication.i2c")
debug_mod = importlib.import_module("cli.commands.development.debug.commands")


def _run_i2c_write(args):
    post = MagicMock()
    with patch.object(i2c_mod, "_resolve_box_with_name", return_value=("10.0.0.1", "box")), \
            patch.object(i2c_mod, "post_net_command", post):
        result = CliRunner().invoke(
            i2c_mod.write, args, obj=SimpleNamespace(netname="i2c1"),
        )
    return result, post


@pytest.mark.parametrize("data", ["0x", "0X"])
def test_i2c_write_empty_hex_is_a_usage_error(data):
    result, post = _run_i2c_write([data, "--address", "0x48"])
    assert result.exit_code == 2, result.output
    post.assert_not_called()


def test_i2c_write_empty_data_file_is_a_usage_error(tmp_path):
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    result, post = _run_i2c_write(["--address", "0x48", "--data-file", str(empty)])
    assert result.exit_code == 2, result.output
    post.assert_not_called()


def test_i2c_write_without_data_is_a_usage_error():
    result, post = _run_i2c_write(["--address", "0x48"])
    assert result.exit_code == 2, result.output
    post.assert_not_called()


def test_i2c_write_with_data_still_sends():
    result, post = _run_i2c_write(["0x0A03", "--address", "0x48"])
    assert result.exit_code == 0, result.output
    assert post.call_args.kwargs["data"] == [0x0A, 0x03]


@pytest.mark.parametrize("length", ["0", "-4", "0x0"])
def test_memrd_rejects_non_positive_length(length):
    client = MagicMock()
    with patch.object(debug_mod, "_resolve_box_with_username", return_value=("box", "u")), \
            patch.object(debug_mod, "_get_debug_net", return_value={"name": "debug1"}), \
            patch.object(debug_mod, "_resolve_debug_scripts", return_value=(None, None)), \
            patch.object(debug_mod, "_get_service_client", return_value=client):
        result = CliRunner().invoke(
            debug_mod.memrd, ["--", "0x20000000", length],
            obj=SimpleNamespace(net_name="debug1"),
        )
    assert result.exit_code == 2, result.output
    client.read_memory.assert_not_called()
