#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager gpi NET` and `lager gpo NET LEVEL` with a null or missing level.

Both commands passed the reply's ``value`` straight to ``int()``, so a reply
with ``"value": null`` or no ``value`` ended with a TypeError traceback. They
now exit 1 with an error naming the missing reading, as `lager adc` and
`lager gpi --wait-for` already do.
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

gpi_mod = importlib.import_module("cli.commands.measurement.gpi")
gpo_mod = importlib.import_module("cli.commands.measurement.gpo")


class _Obj:
    """Settable stand-in for the LagerContext."""


def _run(mod, cmd, args, reply):
    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout=None, **params):
        return reply

    patches = [
        patch.object(mod, "post_net_command", fake_post),
        patch.object(mod, "resolve_box_locked", lambda *a, **k: "1.2.3.4"),
        patch.object(mod, "validate_net_exists",
                     lambda ctx, ip, name, role: {"name": name}),
        patch.object(mod, "get_default_net", lambda ctx, t: None),
    ]
    if hasattr(mod, "split_value_from_net"):
        patches.append(patch.object(mod, "split_value_from_net",
                                    lambda ip, net, val, default, role, f: (net, val)))
    for p in patches:
        p.start()
    try:
        return CliRunner().invoke(cmd, args, obj=_Obj())
    finally:
        for p in patches:
            p.stop()


_CASES = [
    {"success": True, "value": None, "message": "ok"},
    {"success": True, "message": "ok"},
]


@pytest.mark.parametrize("reply", _CASES)
def test_gpi_null_level_is_a_clean_error(reply):
    result = _run(gpi_mod, gpi_mod.gpi, ["g1", "--box", "b"], reply)
    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "box returned no level reading for net 'g1'" in result.output


@pytest.mark.parametrize("reply", _CASES)
def test_gpo_null_level_is_a_clean_error(reply):
    result = _run(gpo_mod, gpo_mod.gpo, ["g1", "high", "--box", "b"], reply)
    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "box returned no level reading for net 'g1'" in result.output


def test_gpi_level_still_prints():
    result = _run(gpi_mod, gpi_mod.gpi, ["g1", "--box", "b", "--json"],
                  {"success": True, "value": 1})
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"netname": "g1", "value": 1, "level": "HIGH"}


def test_gpo_level_still_prints():
    result = _run(gpo_mod, gpo_mod.gpo, ["g1", "low", "--box", "b"],
                  {"success": True, "value": 0})
    assert result.exit_code == 0, result.output
    assert "GPIO 'g1' set to LOW" in result.output
