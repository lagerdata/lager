#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""A group-level `--box` reaches the subcommand in battery, scope, logic and usb.

Each of these groups accepts `--box` before the net name but used it only to
list nets: `lager battery --box B batt1 enable --yes` resolved its box from
the subcommand's own `--box`, which was None, and so drove the default box.
`group_box` in cli/core/net_helpers.py now falls back to the nearest
enclosing group's `--box`, including through a nested group such as
`lager scope --box B NET measure vpp`, and a subcommand's own `--box` wins.

Each test stops at the box lookup, so no request is ever sent.
"""

from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

net_helpers = importlib.import_module("cli.core.net_helpers")
battery_mod = importlib.import_module("cli.commands.power.battery")
scope_mod = importlib.import_module("cli.commands.measurement.scope")
logic_mod = importlib.import_module("cli.commands.measurement.logic")
usb_mod = importlib.import_module("cli.commands.communication.usb")


class _Stop(Exception):
    """Raised by the patched box lookup, after it records the box it was given."""


def _run(mod, group, args):
    seen = []

    def fake_resolve_locked(ctx, box, cmd, **kwargs):
        seen.append(box)
        raise _Stop

    with patch.object(mod, "resolve_box_locked", fake_resolve_locked), \
            patch.object(mod, "resolve_box", lambda *a, **k: "1.2.3.4"), \
            patch.object(mod, "get_default_net", lambda ctx, role: None):
        result = CliRunner().invoke(group, args, obj=SimpleNamespace())
    assert isinstance(result.exception, _Stop), result.output
    return seen


CASES = [
    pytest.param(battery_mod, battery_mod.battery, ["batt1", "enable", "--yes"], id="battery-enable"),
    pytest.param(battery_mod, battery_mod.battery, ["batt1", "soc", "80"], id="battery-soc"),
    pytest.param(scope_mod, scope_mod.scope, ["scope1", "enable"], id="scope-enable"),
    pytest.param(scope_mod, scope_mod.scope, ["scope1", "measure", "vpp"], id="scope-measure-vpp"),
    pytest.param(logic_mod, logic_mod.logic, ["logic1", "start"], id="logic-start"),
    pytest.param(logic_mod, logic_mod.logic, ["logic1", "measure", "freq"], id="logic-measure-freq"),
    pytest.param(usb_mod, usb_mod.usb, ["usb1", "state"], id="usb-state"),
    pytest.param(usb_mod, usb_mod.usb, ["usb1", "enable"], id="usb-enable"),
]


@pytest.mark.parametrize("mod, group, args", CASES)
def test_group_box_serves_a_subcommand_without_one(mod, group, args):
    assert _run(mod, group, ["--box", "BENCH", *args]) == ["BENCH"]


@pytest.mark.parametrize("mod, group, args", CASES)
def test_subcommand_box_wins_over_the_group_box(mod, group, args):
    assert _run(mod, group, ["--box", "GROUP", *args, "--box", "LEAF"]) == ["LEAF"]


@pytest.mark.parametrize("mod, group, args", CASES)
def test_no_box_anywhere_still_means_the_default(mod, group, args):
    assert _run(mod, group, args) == [None]


def test_group_box_helper_prefers_the_nearest_group():
    seen = []

    @click.group()
    @click.option("--box")
    def outer(box):
        pass

    @outer.group()
    @click.option("--box")
    def inner(box):
        pass

    @inner.command()
    @click.option("--box")
    @click.pass_context
    def leaf(ctx, box):
        seen.append(net_helpers.group_box(ctx, box))

    runner = CliRunner()
    for args in (["--box", "A", "inner", "--box", "B", "leaf"],
                 ["--box", "A", "inner", "leaf"],
                 ["inner", "leaf"],
                 ["--box", "A", "inner", "leaf", "--box", "C"]):
        result = runner.invoke(outer, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output
    assert seen == ["B", "A", None, "C"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
