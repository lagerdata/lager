# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""``lager.bench``: a script's typed, read-only view of the DUT and its nets.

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
    monkeypatch.setattr(bench, "_cache", {"key": None, "duts": (), "nets": ()})
    return saved, bench_json


def test_dut_defaults_to_the_active_slot(files):
    d = bench.dut()
    assert isinstance(d, bench.DutContext)
    assert (d.name, d.mcu, d.firmware) == ("sensor-v2", "nRF52840", "1.4.0")
    assert d.key_peripherals == ("BME280",)
    assert d.subsystems[0].nets == ("VDD",)
    assert d.schematic_refs[0].url == "https://example.com/s.pdf"


def test_dut_by_name_and_unknown_name(files):
    assert bench.dut("old-board").active is False
    with pytest.raises(LookupError, match="sensor-v2"):
        bench.dut("nope")
    assert [d.name for d in bench.duts()] == ["old-board", "sensor-v2"]


def test_no_bench_json_gives_an_empty_dut(files):
    _saved, bench_json = files
    os.remove(bench_json)
    assert bench.dut() == bench.DutContext()
    assert bench.dut().name == ""
    assert bench.duts() == []


def test_net_metadata(files):
    vdd = bench.net("VDD")
    assert isinstance(vdd, bench.NetMetadata)
    assert vdd.net_type == "power-supply"
    assert vdd.purpose == "main 3V3 rail"
    assert vdd.dut_connection == "J1 pin 2"
    assert vdd.test_hints == ("keep under 3.6 V",)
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


def test_net_by_alias_and_unknown_net(files):
    assert bench.net("DEBUG").name == "SWD"
    with pytest.raises(InvalidNetError):
        bench.net("NOPE")


def test_net_metadata_alias_on_net(files):
    assert Net.metadata("VDD") == bench.net("VDD")


def test_values_are_read_only(files):
    with pytest.raises(dataclasses.FrozenInstanceError):
        bench.dut().name = "other"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        bench.net("VDD").purpose = "x"  # type: ignore[misc]


def test_reread_when_a_file_changes(files):
    saved, _bench_json = files
    assert bench.net("VDD").purpose == "main 3V3 rail"
    changed = [dict(SAVED[0], purpose="rail for the radio"), SAVED[1]]
    saved.write_text(json.dumps(changed) + " ")  # size changes even if mtime does not
    assert bench.net("VDD").purpose == "rail for the radio"


def test_exported_from_lager():
    import lager
    assert lager.bench is bench
