#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`reading_float` with a non-numeric `value` in a /net/command reply.

`reading_float` (cli/core/net_helpers.py) turned a null `value` into a clean
error but passed anything else to `float()`. A string such as "N/A", a list or
an object ended `lager thermocouple`, `lager dac`, `lager adc` and the other
callers with a ValueError or TypeError traceback, and a "NaN" or "inf" string
was printed as a reading. They now exit 1 with the same error as a null.
"""

from __future__ import annotations

import importlib
import os
import sys

import pytest
from click.testing import CliRunner
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

net_helpers = importlib.import_module("cli.core.net_helpers")
tc_mod = importlib.import_module("cli.commands.measurement.thermocouple")

_BAD = ["N/A", "", [1.0], {"v": 1.0}, "nan", "inf", True]


@pytest.mark.parametrize("value", _BAD)
def test_non_numeric_value_exits_cleanly(value):
    with pytest.raises(SystemExit) as exc:
        net_helpers.reading_float(value, "tc1", "temperature")
    assert exc.value.code == 1


@pytest.mark.parametrize("value, expected", [(21.5, 21.5), (3, 3.0), ("1.25", 1.25)])
def test_numeric_value_still_converts(value, expected):
    assert net_helpers.reading_float(value, "tc1", "temperature") == expected


def _run_thermocouple(value):
    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False, **params):
        return {"success": True, "value": value}
    with patch.object(tc_mod, "post_net_command", fake_post), \
         patch.object(tc_mod, "resolve_box_locked", lambda *a, **k: "1.2.3.4"), \
         patch.object(tc_mod, "validate_net_exists",
                      lambda ctx, ip, name, role: {"name": name}), \
         patch.object(tc_mod, "display_nets", MagicMock()), \
         patch.object(tc_mod, "get_default_net", lambda ctx, t: None):
        return CliRunner().invoke(tc_mod.thermocouple, ["tc1"])


def test_thermocouple_string_reading_is_a_clean_error():
    result = _run_thermocouple("N/A")
    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "box returned no temperature reading for net 'tc1'" in result.output


def test_thermocouple_numeric_reading_still_prints():
    result = _run_thermocouple(21.5)
    assert result.exit_code == 0, result.output
    assert "21.5" in result.output
