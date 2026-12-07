# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager dut` reads /etc/lager/bench.json over SSH and writes the whole file
back. A bench.json that does not parse, or is not a JSON object, must stop
the command: reading it as {} made `add-doc` overwrite the file with only
the new DUT block, which deleted every other key.
"""

import importlib

import pytest
from click.testing import CliRunner

dut = importlib.import_module("cli.commands.box.dut")

BOX_IP = "192.0.2.10"


@pytest.fixture
def box(monkeypatch):
    """A fake box: ``state['bench']`` is the file body, writes are recorded."""
    state = {"bench": "", "writes": []}

    def runner(ip, cmd, stdin=None, **_kwargs):
        if cmd.startswith("cat /etc/lager/bench.json"):
            return 0, state["bench"], ""
        state["writes"].append(stdin)
        return 0, "", ""

    monkeypatch.setattr(dut, "default_ssh_runner", runner)
    monkeypatch.setattr(dut, "_resolve_box", lambda ctx, box: BOX_IP)
    monkeypatch.setattr(dut, "resolve_box_user", lambda ip: "lagerdata")
    return state


def _add_doc():
    return CliRunner().invoke(
        dut.box_dut,
        ["add-doc", "--box", "b", "--title", "Main schematic",
         "--url", "https://example.com/s.pdf"],
    )


@pytest.mark.parametrize("body", [
    '{"instruments": {"supply": "x"},}\n',  # trailing comma
    '["not", "an", "object"]\n',
])
def test_add_doc_refuses_unreadable_bench_json(box, body):
    box["bench"] = body
    result = _add_doc()
    assert result.exit_code != 0
    assert box["writes"] == []
    assert "bench.json" in result.output


@pytest.mark.parametrize("body", [
    '{"instruments": {"supply": "x"},}\n',
    '["not", "an", "object"]\n',
])
def test_show_fails_on_unreadable_bench_json(box, body):
    box["bench"] = body
    result = CliRunner().invoke(dut.box_dut, ["show", "--box", "b"])
    assert result.exit_code != 0
    assert box["writes"] == []


def test_add_doc_keeps_other_keys(box):
    box["bench"] = '{"instruments": {"supply": "x"}}\n'
    result = _add_doc()
    assert result.exit_code == 0, result.output
    assert len(box["writes"]) == 1
    assert '"instruments"' in box["writes"][0]
    assert "https://example.com/s.pdf" in box["writes"][0]


def test_missing_bench_json_reads_as_empty(box):
    box["bench"] = ""
    result = _add_doc()
    assert result.exit_code == 0, result.output
    assert len(box["writes"]) == 1
