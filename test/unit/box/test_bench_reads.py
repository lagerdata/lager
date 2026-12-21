# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""``lager.bench``: a script's typed, read-only view of its nets.

The data is what ``GET /bench`` serves: saved nets plus ``bench.json``,
merged by the bench loader. These tests write both files to a temp dir and
point the module at them.
"""

from __future__ import annotations

import dataclasses
import json
import os

import pytest

bench = pytest.importorskip("lager.bench")
from lager.nets.net import InvalidNetError, Net  # noqa: E402

SAVED = [
    {"name": "VDD", "role": "power-supply", "instrument": "Rigol_DP821", "pin": 1,
     "address": "USB0::X", "purpose": "main 3V3 rail", "dut_connection": "J1 pin 2",
     "test_hints": ["keep under 3.6 V"],
     "safety_limits": {"max_voltage": 3.6, "max_current": 0.5}},
    {"name": "SWD", "role": "debug", "instrument": "J-Link", "address": "123"},
]
BENCH = {
    "dut_slots": [
        {"name": "old-board", "active": False},
        {"name": "sensor-v2", "active": True, "mcu": "nRF52840", "firmware": "1.4.0",
         "purpose": "sensor regression", "key_peripherals": ["BME280"],
         "subsystems": [{"name": "power", "summary": "3V3 LDO", "nets": ["VDD"]}],
         "schematic_refs": [{"title": "Main schematic", "url": "https://example.com/s.pdf"}]},
    ],
    "net_overrides": [{"name": "SWD", "aliases": ["DEBUG"]}],
}


@pytest.fixture
def files(tmp_path, monkeypatch):
    saved = tmp_path / "saved_nets.json"
    bench_json = tmp_path / "bench.json"
    saved.write_text(json.dumps(SAVED))
    bench_json.write_text(json.dumps(BENCH))
    monkeypatch.setattr(bench, "SAVED_NETS_PATH", str(saved))
    monkeypatch.setattr(bench, "BENCH_JSON_PATH", str(bench_json))
    monkeypatch.setattr(bench, "_cache", {"key": None, "nets": ()})
    return saved, bench_json


def test_net_metadata(files):
    vdd = bench.net("VDD")
    assert isinstance(vdd, bench.NetMetadata)
    assert vdd.net_type == "power-supply"
    assert (vdd.instrument, vdd.channel) == ("Rigol_DP821", "1")
    assert vdd.safety_limits == bench.SafetyLimits(max_voltage=3.6, max_current=0.5)
    assert bench.net("SWD").safety_limits is None
    assert {n.name for n in bench.nets()} == {"VDD", "SWD"}


def test_safety_limits_are_the_enforced_ones(files, monkeypatch):
    """A bench policy's signed limits tighten the saved ones, as lager.safety does."""
    policy = pytest.importorskip("lager.policy")

    def effective_limits(name, saved, **_):
        if name == "VDD":
            return dict(saved or {}, max_voltage=3.4, allow_destructive=False)
        return saved
    monkeypatch.setattr(policy, "effective_limits", effective_limits)
    limits = bench.net("VDD").safety_limits
    assert (limits.max_voltage, limits.max_current, limits.allow_destructive) == (3.4, 0.5, False)


def test_descriptions_and_the_dut_are_not_exposed(files):
    # The box keeps them for the control plane; scripts do not see them.
    fields = {f.name for f in dataclasses.fields(bench.NetMetadata)}
    assert not fields & {"purpose", "notes", "tags", "dut_connection", "test_hints"}
    assert not hasattr(bench, "dut") and not hasattr(bench, "duts")


def test_net_by_alias_and_unknown_net(files):
    assert bench.net("DEBUG").name == "SWD"
    with pytest.raises(InvalidNetError):
        bench.net("NOPE")


def test_net_metadata_alias_on_net(files):
    assert Net.metadata("VDD") == bench.net("VDD")


def test_values_are_read_only(files):
    with pytest.raises(dataclasses.FrozenInstanceError):
        bench.net("VDD").instrument = "x"  # type: ignore[misc]


def test_reread_when_a_file_changes(files):
    saved, _bench_json = files
    assert bench.net("VDD").instrument == "Rigol_DP821"
    changed = [dict(SAVED[0], instrument="Rigol_DP832"), SAVED[1]]
    saved.write_text(json.dumps(changed) + " ")  # size changes even if mtime does not
    assert bench.net("VDD").instrument == "Rigol_DP832"


def test_exported_from_lager():
    import lager
    assert lager.bench is bench
