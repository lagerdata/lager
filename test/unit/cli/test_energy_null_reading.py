#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager energy NET read|stats` with a null reading in the box's reply.

The box replaces every NaN or infinity in a reply with null, nested dicts
included (`_json_safe` in box/lager/http_handlers/net_command.py). The text
output used to pass those nulls straight to `fmt_si`, so the command ended
with a TypeError traceback, and a null `value` ended with a KeyError. It now
exits 1 with an error naming the missing reading, as `lager watt NET all`
already does. The JSON output carries the null through unchanged.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

energy_mod = importlib.import_module("cli.commands.measurement.energy")
energy_group = energy_mod.energy


class _Obj:
    """Settable stand-in for the LagerContext (the group stashes attrs on it)."""


def _run(args, value):
    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout=None, **params):
        return {"success": True, "value": value, "message": "ok"}

    with patch.object(energy_mod, "post_net_command", fake_post), \
         patch.object(energy_mod, "resolve_box", lambda *a, **k: "1.2.3.4"), \
         patch.object(energy_mod, "resolve_box_locked", lambda *a, **k: "1.2.3.4"), \
         patch.object(energy_mod, "validate_net_exists",
                      lambda ctx, ip, name, role: {"name": name}), \
         patch.object(energy_mod, "display_nets", MagicMock()), \
         patch.object(energy_mod, "get_default_net", lambda ctx, t: None):
        return CliRunner().invoke(energy_group, args, obj=_Obj())


_STAT = {"mean": 1.0, "min": 0.5, "max": 1.5, "std": 0.1}
_ENERGY = {"duration_s": 1.0, "energy_j": 1.0, "energy_wh": 0.0003,
           "charge_c": 0.3, "charge_ah": 0.0001}
_STATS = {"duration_s": 1.0, "current": _STAT, "voltage": _STAT, "power": _STAT}


@pytest.mark.parametrize("subcmd, value, missing", [
    ("read", {**_ENERGY, "energy_j": None}, "energy_j"),
    ("read", {**_ENERGY, "charge_ah": None}, "charge_ah"),
    ("read", None, "duration_s"),
    ("stats", {**_STATS, "power": {**_STAT, "std": None}}, "power std"),
    ("stats", {**_STATS, "current": None}, "current mean"),
    ("stats", None, "duration_s"),
])
def test_null_reading_is_a_clean_error(subcmd, value, missing):
    result = _run(["e1", subcmd], value)
    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert f"box returned no {missing} reading for net 'e1'" in result.output


@pytest.mark.parametrize("subcmd, value", [("read", _ENERGY), ("stats", _STATS)])
def test_finite_reading_still_prints(subcmd, value):
    result = _run(["e1", subcmd], value)
    assert result.exit_code == 0, result.output
    assert "'e1'" in result.output


def test_json_output_keeps_the_null():
    result = _run(["e1", "read", "--json"], {**_ENERGY, "energy_j": None})
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["energy_j"] is None


@pytest.mark.parametrize("args", [
    ["e1", "read"], ["e1", "stats"], ["e1", "read", "--json"], ["e1", "stats", "--json"],
])
@pytest.mark.parametrize("value", [5, [1, 2], "reading"])
def test_non_object_value_is_a_clean_error(args, value):
    result = _run(args, value)
    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "unexpected" in result.output
