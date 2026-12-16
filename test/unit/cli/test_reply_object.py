# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``reply_object``: the ``value`` of a box reply that must be an object.

``post_net_command`` and ``post_box_command`` check only that the reply itself
is an object. Commands then read ``value`` with ``result.get("value") or {}``
and splat it or call ``.get()`` on it, so a number, list or string there ended
in a TypeError or AttributeError traceback. ``reply_object`` keeps a null or
missing value as ``{}`` and exits 1 naming the action and net for any other
type. The guard below keeps the unchecked form from coming back.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

net_helpers = importlib.import_module("cli.core.net_helpers")
reply_object = net_helpers.reply_object

CLI_COMMANDS = Path(__file__).resolve().parents[3] / "cli" / "commands"


@pytest.mark.parametrize("result", [{}, {"value": None}])
def test_null_or_missing_value_reads_as_empty(result):
    assert reply_object(result, "state", "e1") == {}


def test_an_object_is_returned_as_is():
    value = {"a": 1}
    assert reply_object({"value": value}, "state", "e1") is value


@pytest.mark.parametrize("value, kind", [(5, "int"), ([1, 2], "list"), ("x", "str"),
                                         (0, "int"), ([], "list"), ("", "str")])
def test_any_other_type_exits_1_naming_the_reply(capsys, value, kind):
    with pytest.raises(SystemExit) as exc:
        reply_object({"value": value}, "state", "e1")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "unexpected state reply for net 'e1'" in err
    assert f"a {kind}, not an object" in err


def test_without_a_net_the_message_names_only_the_action(capsys):
    with pytest.raises(SystemExit):
        reply_object({"value": 5}, "scan")
    err = capsys.readouterr().err
    assert "unexpected scan reply:" in err and "for net" not in err


def test_webcam_all_commands_skip_a_webcam_with_a_bad_value(monkeypatch):
    """One webcam answering with a non-object fails that webcam, not the run."""
    webcam = importlib.import_module("cli.commands.utility.webcam")
    replies = {"cam1": {"success": True, "value": 5},
               "cam2": {"success": True, "value": {"stopped": True}}}
    monkeypatch.setattr(webcam, "_post_webcam",
                        lambda ctx, ip, net, action, **k: replies[net])
    monkeypatch.setattr(webcam, "_list_webcam_nets",
                        lambda ctx, ip: [{"name": "cam1"}, {"name": "cam2"}])
    out = webcam._run_webcam_command(None, "1.2.3.4", "stop-all")
    assert out["results"] == [
        {"net": "cam1", "success": False, "error": "failed"},
        {"net": "cam2", "success": True, "was_running": True},
    ]


# Where the unchecked form stays on purpose: wifi only re-prints the value as
# JSON, which works for any type, and the webcam *-all loops read replies that
# _try_post_webcam has already passed through reply_object.
_ALLOWED = {
    ("communication/wifi.py", 2),
    ("utility/webcam.py", 3),
}
_UNCHECKED = re.compile(r"""\.get\(\s*["']value["']\s*\)\s*or\s*\{\}""")


def test_no_command_reads_a_reply_value_unchecked():
    found = {}
    for path in sorted(CLI_COMMANDS.rglob("*.py")):
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                 if not ln.lstrip().startswith("#")]
        n = len(_UNCHECKED.findall("\n".join(lines)))
        if n:
            found[path.relative_to(CLI_COMMANDS).as_posix()] = n
    assert set(found.items()) == _ALLOWED, (
        "use reply_object(result, action, netname) for a reply value that must "
        f"be an object; unchecked reads: {found}")
