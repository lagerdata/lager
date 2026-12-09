#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""A group-level `--box` reaches the subcommand in `lager supply` and `lager eload`.

Both groups accept `--box` and use it to list nets, but their subcommands
read only their own `--box`. `lager supply --box B supply1 enable --yes`
therefore drove the supply on the default box, not on B. As in
`lager energy` and `lager solar`, a group-level `--box` now serves a
subcommand that was given none, and a subcommand's own `--box` wins.
"""

from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

supply_mod = importlib.import_module("cli.commands.power.supply")
eload_mod = importlib.import_module("cli.commands.power.eload")


class _Obj:
    """Settable stand-in for the LagerContext (the groups stash attrs on it)."""


def _run(mod, group, args, extra_patches=()):
    boxes: list[tuple[str, object]] = []

    def fake_resolve(ctx, box, read_only=False):
        boxes.append(("resolve_box", box))
        return "1.2.3.4"

    def fake_resolve_locked(ctx, box, cmd, **kwargs):
        boxes.append(("resolve_box_locked", box))
        return "1.2.3.4"

    patches = [
        patch.object(mod, "resolve_box", fake_resolve),
        patch.object(mod, "resolve_box_locked", fake_resolve_locked),
        patch.object(mod, "display_nets", MagicMock()),
        patch.object(mod, "get_default_net", lambda ctx, t: None),
        *extra_patches,
    ]
    for p in patches:
        p.start()
    try:
        result = CliRunner().invoke(group, args, obj=_Obj(), catch_exceptions=False)
    finally:
        for p in reversed(patches):
            p.stop()
    return result, boxes


def _supply(args):
    return _run(supply_mod, supply_mod.supply, args, [
        patch.object(supply_mod, "_run_backend", MagicMock()),
        patch.object(supply_mod, "validate_net_exists",
                     lambda ctx, ip, name, role: {"name": name}),
    ])


def _eload(args):
    post = MagicMock(return_value={"value": 0.5})
    return _run(eload_mod, eload_mod.eload, args, [
        patch.object(eload_mod, "post_net_command", post),
    ])


@pytest.mark.parametrize("subcmd", [["state"], ["enable", "--yes"], ["disable", "--yes"]])
def test_supply_group_box_serves_a_subcommand_without_one(subcmd):
    result, boxes = _supply(["--box", "BENCH", "supply1", *subcmd])
    assert result.exit_code == 0, result.output
    assert boxes == [("resolve_box_locked", "BENCH")]


def test_supply_subcommand_box_wins():
    result, boxes = _supply(["--box", "GROUP", "supply1", "state", "--box", "LEAF"])
    assert result.exit_code == 0, result.output
    assert boxes == [("resolve_box_locked", "LEAF")]


def test_supply_no_box_still_uses_the_default():
    result, boxes = _supply(["supply1", "state"])
    assert result.exit_code == 0, result.output
    assert boxes == [("resolve_box_locked", None)]


@pytest.mark.parametrize("subcmd", [["cc", "0.5"], ["cc"]])
def test_eload_group_box_serves_a_subcommand_without_one(subcmd):
    result, boxes = _eload(["--box", "BENCH", "eload1", *subcmd])
    assert result.exit_code == 0, result.output
    assert boxes == [("resolve_box_locked", "BENCH")]


def test_eload_subcommand_box_wins():
    result, boxes = _eload(["--box", "GROUP", "eload1", "cc", "--box", "LEAF"])
    assert result.exit_code == 0, result.output
    assert boxes == [("resolve_box_locked", "LEAF")]


def test_eload_no_box_still_uses_the_default():
    result, boxes = _eload(["eload1", "cc"])
    assert result.exit_code == 0, result.output
    assert boxes == [("resolve_box_locked", None)]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
