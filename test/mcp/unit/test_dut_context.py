# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the DUT context feature.

Covers:
- New schema types (DocRef, SubSystem, DUTContext).
- Net metadata (purpose/notes/tags) loading in the bench loader.
- DUT-context parsing from bench.json (both ``dut_slots`` and the
  single-DUT ``dut_context`` short-form).
- ``discover_dut`` / ``cite_schematic`` tools.
- Enrichment of ``discover_bench(net_name)`` with subsystem + doc refs.
- DUT context threading into ``plan_firmware_test``.
- ``lager://dut/context`` and ``lager://dut/overview.md`` resources.
"""

import functools
import json

import pytest

from lager.mcp.schemas.bench import (
    BenchDefinition,
    DocRef,
    DUTContext,
    InstrumentDescriptor,
    SubSystem,
)
from lager.mcp.schemas.net import NetDescriptor
from lager.mcp.engine.bench_loader import (
    _dut_context_from_raw,
    _net_from_raw,
    load_from_dicts,
)


def _call_dut(dut_tools):
    """Call discover_dut with a None ctx.

    discover_dut takes the SDK-injected ``ctx`` first. These tests exercise the
    payload, not the host echo, so None is correct: connecting_host() returns
    None and the ``--box`` hint keeps its <box-ip> placeholder.
    """
    fn = getattr(dut_tools.discover_dut, "fn", dut_tools.discover_dut)
    return fn(None)


# ---------------------------------------------------------------------------
# Schema basics
# ---------------------------------------------------------------------------

class TestDocRef:
    def test_minimal(self):
        d = DocRef(title="Main schematic", repo_path="docs/sch.pdf")
        assert d.title == "Main schematic"
        assert d.kind == "other"
        assert d.url is None
        assert d.external_id is None
        assert d.external_url is None

    def test_full(self):
        d = DocRef(
            title="Power tree",
            kind="schematic",
            repo_path="docs/sch.pdf",
            url="https://example.com/sch.pdf",
            pages="3-5",
            notes="See sheet POWER",
        )
        assert d.kind == "schematic"
        assert d.url and d.repo_path  # both allowed

    def test_a_ref_with_no_locator_is_refused(self):
        """A title and a page hint say nothing about where the document is."""
        with pytest.raises(ValueError, match="at least one of"):
            DocRef(title="Main schematic", pages="3")

    @pytest.mark.parametrize(
        "locator", ["url", "repo_path", "external_id", "external_url"],
    )
    def test_each_locator_alone_is_enough(self, locator):
        d = DocRef(title="Main schematic", **{locator: "x"})
        assert getattr(d, locator) == "x"

    def test_unknown_fields_survive_a_dump(self):
        d = DocRef(title="Main schematic", url="https://example.com/s.pdf", revision="B")
        assert d.model_dump(exclude_none=True)["revision"] == "B"


class TestSubSystem:
    def test_defaults(self):
        s = SubSystem(name="Flash subsystem")
        assert s.name == "Flash subsystem"
        assert s.nets == []
        assert s.doc_refs == []

    def test_with_nets_and_refs(self):
        s = SubSystem(
            name="Power tree",
            summary="PMIC + LDOs",
            nets=["psu1", "psu2"],
            doc_refs=[DocRef(title="Power sheet", kind="schematic",
                             repo_path="docs/sch.pdf", pages="2")],
        )
        assert s.nets == ["psu1", "psu2"]
        assert s.doc_refs[0].pages == "2"


class TestDUTContext:
    def test_defaults(self):
        d = DUTContext(name="main")
        assert d.name == "main"
        assert d.active is True
        assert d.purpose == ""
        assert d.subsystems == []

    def test_all_doc_refs_combines(self):
        d = DUTContext(
            name="main",
            schematic_refs=[DocRef(title="A", repo_path="a.pdf")],
            datasheet_refs=[DocRef(title="B", repo_path="b.pdf")],
            firmware_refs=[DocRef(title="C", repo_path="c.pdf")],
            extra_docs=[DocRef(title="D", repo_path="d.pdf")],
            subsystems=[
                SubSystem(name="X", doc_refs=[DocRef(title="E", repo_path="e.pdf")]),
            ],
        )
        titles = [r.title for r in d.all_doc_refs()]
        assert titles == ["A", "B", "C", "D", "E"]

    def test_subsystem_for_net(self):
        d = DUTContext(
            name="main",
            subsystems=[
                SubSystem(name="Flash", nets=["flash_cs", "flash_clk"]),
                SubSystem(name="Power", nets=["psu1"]),
            ],
        )
        assert d.subsystem_for_net("flash_cs").name == "Flash"
        assert d.subsystem_for_net("psu1").name == "Power"
        assert d.subsystem_for_net("nope") is None


class TestBenchDUTSlots:
    def test_dut_slots_accept_dut_context(self):
        bench = BenchDefinition(dut_slots=[DUTContext(name="main", purpose="x")])
        assert bench.dut_slots[0].purpose == "x"

    def test_primary_dut_prefers_active(self):
        bench = BenchDefinition(dut_slots=[
            DUTContext(name="a", active=False, purpose="inactive"),
            DUTContext(name="b", active=True, purpose="active"),
        ])
        assert bench.primary_dut().name == "b"

    def test_primary_dut_falls_back_to_first(self):
        bench = BenchDefinition(dut_slots=[
            DUTContext(name="only", active=False),
        ])
        assert bench.primary_dut().name == "only"

    def test_primary_dut_none_when_empty(self):
        assert BenchDefinition().primary_dut() is None


# ---------------------------------------------------------------------------
# Net metadata loading
# ---------------------------------------------------------------------------

class TestNetFromRaw:
    def test_purpose_and_notes_pass_through(self):
        nd = _net_from_raw({
            "name": "spi1", "role": "spi",
            "purpose": "flash bus",
            "notes": "idle high",
        })
        assert nd.purpose == "flash bus"
        assert nd.notes == "idle high"

    def test_description_is_ignored_but_the_control_plane_fields_pass_through(self):
        """``description`` became ``purpose`` in v0.24.0 and is never read.

        ``dut_connection`` and ``test_hints`` were dropped in the same
        release and are back as first-class fields: they are what the
        control plane keeps per net, and they now reach the agent through
        ``discover_bench``, ``cite_schematic`` and the bench manifest, so
        accepting them no longer means writing keys nothing reads.
        """
        nd = _net_from_raw({
            "name": "uart1", "role": "uart",
            "description": "DUT debug CLI",
            "dut_connection": "PA9/PA10",
            "test_hints": ["boot banner"],
        })
        assert nd.purpose == ""
        assert nd.notes == ""
        assert not hasattr(nd, "description")
        assert nd.dut_connection == "PA9/PA10"
        assert nd.test_hints == ["boot banner"]

    def test_tags_pass_through(self):
        nd = _net_from_raw({
            "name": "psu1", "role": "power-supply",
            "tags": ["power", "rail"],
        })
        assert nd.tags == ["power", "rail"]


class TestNetOverrides:
    def test_override_sets_purpose_and_notes(self):
        bench = load_from_dicts(
            raw_nets=[{"name": "psu1", "role": "power-supply"}],
            bench_cfg={
                "net_overrides": [
                    {"name": "psu1", "purpose": "canonical", "notes": "n"},
                ],
            },
        )
        assert bench.nets[0].purpose == "canonical"
        assert bench.nets[0].notes == "n"


# ---------------------------------------------------------------------------
# DUT context parsing from bench.json
# ---------------------------------------------------------------------------

class TestDUTContextFromRaw:
    def test_minimal_legacy_shape(self):
        d = _dut_context_from_raw({"name": "slot0", "active": True, "board_profile": "nrf52840"})
        assert d.name == "slot0"
        assert d.board_profile == "nrf52840"
        assert d.purpose == ""

    def test_rich_shape(self):
        d = _dut_context_from_raw({
            "name": "main",
            "purpose": "Power regression",
            "summary": "STM32 box",
            "mcu": "STM32H7",
            "key_peripherals": ["QSPI flash"],
            "schematic_refs": [{"title": "Main", "kind": "schematic", "repo_path": "x.pdf"}],
            "subsystems": [
                {"name": "Flash", "nets": ["flash_cs"],
                 "doc_refs": [{"title": "Sheet", "kind": "schematic",
                               "repo_path": "docs/sch.pdf", "pages": "3"}]},
            ],
        })
        assert d.purpose == "Power regression"
        assert d.mcu == "STM32H7"
        assert d.schematic_refs[0].title == "Main"
        assert d.subsystems[0].nets == ["flash_cs"]
        assert d.subsystems[0].doc_refs[0].pages == "3"

    def test_skips_doc_refs_without_title(self):
        d = _dut_context_from_raw({
            "name": "main",
            "schematic_refs": [{"kind": "schematic"}],  # missing title
        })
        assert d.schematic_refs == []

    def test_missing_name_raises(self):
        with pytest.raises(ValueError):
            _dut_context_from_raw({"purpose": "no name"})


class TestDocumentLocators:
    """Where a DocRef says its document is, from bench.json to the agent."""

    @staticmethod
    def _schematic_refs(*raw_refs):
        return _dut_context_from_raw(
            {"name": "main", "schematic_refs": list(raw_refs)},
        ).schematic_refs

    @pytest.fixture
    def store_bench(self):
        return load_from_dicts(
            raw_nets=[{"name": "flash_cs", "role": "gpio"}],
            bench_cfg={
                "dut_context": {
                    "name": "main",
                    "schematic_refs": [{
                        "title": "Main schematic", "kind": "schematic",
                        "external_id": "doc-123",
                        "external_url": "https://docs.example.com/d/123",
                    }],
                },
            },
        )

    def test_loader_carries_external_fields(self):
        (ref,) = self._schematic_refs({
            "title": "Main", "kind": "schematic",
            "external_id": "doc-123",
            "external_url": "https://docs.example.com/d/123",
        })
        assert ref.external_id == "doc-123"
        assert ref.external_url == "https://docs.example.com/d/123"

    def test_loader_keeps_keys_it_does_not_map(self):
        (ref,) = self._schematic_refs(
            {"title": "Main", "url": "https://example.com/s.pdf", "revision": "B"},
        )
        assert ref.model_dump(exclude_none=True)["revision"] == "B"

    def test_loader_does_not_copy_its_aliases_as_extras(self):
        (ref,) = self._schematic_refs({"name": "Main", "path": "docs/sch.pdf"})
        dumped = ref.model_dump(exclude_none=True)
        assert dumped["title"] == "Main"
        assert dumped["repo_path"] == "docs/sch.pdf"
        assert "name" not in dumped
        assert "path" not in dumped

    def test_ref_with_no_locator_is_skipped_and_logged(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="lager.mcp.engine.bench_loader"):
            refs = self._schematic_refs(
                {"title": "Bare", "kind": "schematic", "pages": "3"},
                {"title": "Good", "repo_path": "docs/sch.pdf"},
            )
        assert [r.title for r in refs] == ["Good"]
        assert any(
            "Bare" in r.getMessage() and "at least one of" in r.getMessage()
            for r in caplog.records
        )

class TestLoaderDUTContextBlock:
    def test_dut_context_shortform_promotes_to_dut_slots(self):
        bench = load_from_dicts(
            bench_cfg={
                "dut_context": {"name": "only", "purpose": "single DUT", "mcu": "STM32"},
            },
        )
        assert len(bench.dut_slots) == 1
        assert bench.dut_slots[0].purpose == "single DUT"

    def test_dut_slots_list_form(self):
        bench = load_from_dicts(
            bench_cfg={
                "dut_slots": [
                    {"name": "main", "purpose": "primary"},
                    {"name": "spare", "active": False},
                ],
            },
        )
        assert [d.name for d in bench.dut_slots] == ["main", "spare"]
        assert bench.dut_slots[1].active is False

    def test_dut_slots_skips_malformed(self):
        bench = load_from_dicts(
            bench_cfg={
                "dut_slots": [
                    {"name": "good"},
                    {"no_name": "bad"},  # missing name; should be skipped
                    "not a dict",         # also skipped
                ],
            },
        )
        assert [d.name for d in bench.dut_slots] == ["good"]


class TestDanglingNetReferences:
    def test_warns_on_unknown_subsystem_net(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="lager.mcp.engine.bench_loader"):
            load_from_dicts(
                raw_nets=[{"name": "flash_cs", "role": "gpio"}],
                bench_cfg={
                    "dut_context": {
                        "name": "main",
                        "subsystems": [
                            {"name": "Flash", "nets": ["flash_cs", "typo_net"]},
                        ],
                    },
                },
            )
        assert any(
            "typo_net" in r.message and "unknown net" in r.message
            for r in caplog.records
        )

    def test_no_warning_when_all_nets_resolve(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="lager.mcp.engine.bench_loader"):
            load_from_dicts(
                raw_nets=[{"name": "flash_cs", "role": "gpio"}],
                bench_cfg={
                    "dut_context": {
                        "name": "main",
                        "subsystems": [{"name": "Flash", "nets": ["flash_cs"]}],
                    },
                },
            )
        assert not any("unknown net" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

@pytest.fixture
def populated_bench():
    return load_from_dicts(
        raw_nets=[
            {"name": "uart1", "role": "uart",
             "purpose": "DUT debug CLI", "notes": "PA9/PA10"},
            {"name": "flash_cs", "role": "gpio",
             "purpose": "SPI flash chip-select"},
            {"name": "psu1", "role": "power-supply",
             "purpose": "main 3V3 rail"},
        ],
        bench_cfg={
            "box_id": "HW-7",
            "hostname": "hw7",
            "dut_context": {
                "name": "main",
                "purpose": "Power-regression for FeatureA boards",
                "mcu": "STM32H7",
                "key_peripherals": ["QSPI flash"],
                "summary": "STM32H7 DUT under fault injection.",
                "schematic_refs": [{
                    "title": "Main schematic", "kind": "schematic",
                    "repo_path": "docs/sch.pdf",
                }],
                "datasheet_refs": [{
                    "title": "STM32H7 RM", "kind": "datasheet",
                    "url": "https://example.com/rm.pdf", "pages": "150-200",
                }],
                "subsystems": [
                    {"name": "Flash subsystem", "summary": "QSPI",
                     "nets": ["flash_cs"],
                     "doc_refs": [{"title": "Flash sheet", "kind": "schematic",
                                   "repo_path": "docs/sch.pdf", "pages": "3"}]},
                    {"name": "Power tree", "summary": "PMIC",
                     "nets": ["psu1"]},
                ],
            },
        },
    )


class TestAgentsDoNotSeeDescriptions:
    """The box keeps the DUT context and net descriptions for the control
    plane (GET /bench), but no agent tool or resource shows them: a bench is
    described by files in the project's repository instead."""

    HIDDEN = ("purpose", "notes", "tags", "dut_connection", "test_hints")

    def _discover(self, monkeypatch, bench, *args):
        import lager.mcp.tools.discover as discover_tool
        from lager.mcp.engine.capability_graph import build_capability_graph
        graph = build_capability_graph(bench)
        monkeypatch.setattr(discover_tool, "get_bench_and_graph", lambda: (bench, graph))
        fn = getattr(discover_tool.discover_bench, "fn", discover_tool.discover_bench)
        return json.loads(fn(None, *args))

    def test_discover_bench_summary(self, monkeypatch, populated_bench):
        payload = self._discover(monkeypatch, populated_bench)
        assert "dut_slots" not in payload
        for net in payload["nets"]:
            for key in self.HIDDEN:
                assert key not in net

    def test_discover_bench_one_net(self, monkeypatch, populated_bench):
        payload = self._discover(monkeypatch, populated_bench, "uart1")
        assert payload["name"] == "uart1"
        for key in self.HIDDEN + ("dut", "subsystem", "dut_schematic_refs", "metadata_sources"):
            assert key not in payload

    def test_plan_firmware_test(self, monkeypatch, populated_bench):
        import lager.mcp.tools.authoring as authoring
        monkeypatch.setattr("lager.mcp.server_state.get_bench", lambda: populated_bench)
        fn = getattr(authoring.plan_firmware_test, "fn", authoring.plan_firmware_test)
        payload = json.loads(fn("flash driver firmware", "exercise the uart and gpio"))
        assert "dut" not in payload and "additional_duts" not in payload
        steps = [step for phase in payload["phases"] for step in phase["nets"]]
        assert {step["net"] for step in steps} >= {"uart1", "flash_cs"}
        for step in steps:
            for key in self.HIDDEN + ("subsystem", "doc_refs"):
                assert key not in step

    def test_netlist_resource(self, monkeypatch, populated_bench):
        import lager.mcp.resources.netlist as netlist
        monkeypatch.setattr(netlist, "get_bench", lambda: populated_bench)
        captured = {}

        class _MCP:
            def resource(self, uri):
                def deco(fn):
                    captured[uri] = fn
                    return fn
                return deco

        netlist.register(_MCP())
        nets = json.loads(captured["lager://bench/netlist"]())
        assert {n["name"] for n in nets} == {"uart1", "flash_cs", "psu1"}
        for net in nets:
            for key in self.HIDDEN:
                assert key not in net

    def test_bench_identity_resource(self, monkeypatch, populated_bench):
        import lager.mcp.resources.bench_identity as bench_identity_resource
        monkeypatch.setattr(bench_identity_resource, "get_bench", lambda: populated_bench)
        captured = {}

        class _MCP:
            def resource(self, uri):
                def deco(fn):
                    captured[uri] = fn
                    return fn
                return deco

        bench_identity_resource.register(_MCP())
        payload = json.loads(captured["lager://bench/identity"]())
        assert payload == {"box_id": "HW-7", "hostname": "hw7",
                           "version": populated_bench.version}

    def test_the_model_still_carries_them_for_the_control_plane(self, populated_bench):
        uart = next(n for n in populated_bench.nets if n.name == "uart1")
        assert uart.purpose == "DUT debug CLI"
        assert populated_bench.primary_dut().mcu == "STM32H7"


class TestPlanFirmwareTestSnippetLocalization:
    """A plan step's example code must address the step's OWN net.

    Regression guard: get_pattern was localized to the real net name but
    example_snippet was emitted verbatim from the canonical api_reference
    entry, so a step for a net whose name differed from the example's
    placeholder (e.g. bench net ``psu1`` vs canonical ``supply1``) shipped
    a runnable snippet pointing at the wrong hardware.
    """

    @staticmethod
    def _net_get_names(text):
        import re
        return re.findall(r'Net\.get\("([^"]+)"', text or "")

    def _plan(self, monkeypatch, populated_bench):
        import lager.mcp.tools.authoring as authoring
        monkeypatch.setattr("lager.mcp.server_state.get_bench",
                            lambda: populated_bench)
        fn = getattr(authoring.plan_firmware_test, "fn",
                     authoring.plan_firmware_test)
        body = fn("firmware for a board",
                  "bring up the main 3V3 power rail and read the debug CLI over uart")
        return json.loads(body)

    def test_every_snippet_addresses_its_own_net(self, monkeypatch, populated_bench):
        payload = self._plan(monkeypatch, populated_bench)
        seen = set()
        for phase in payload["phases"]:
            for step in phase["nets"]:
                seen.add(step["net"])
                for key in ("get_pattern", "example_snippet"):
                    for name in self._net_get_names(step.get(key)):
                        assert name == step["net"], (
                            f"{key} for step '{step['net']}' references "
                            f"net '{name}'"
                        )
        # The mismatch case must actually be exercised, else the test is vacuous.
        assert "psu1" in seen, "psu1 step not in plan; fixture/goals drifted"

    def test_canonical_placeholder_does_not_leak(self, monkeypatch, populated_bench):
        payload = self._plan(monkeypatch, populated_bench)
        for phase in payload["phases"]:
            for step in phase["nets"]:
                if step["net"] == "psu1":
                    assert '"supply1"' not in step.get("example_snippet", "")
                    return
        pytest.fail("psu1 step not found in plan")


# ---------------------------------------------------------------------------
# discover_bench / get_test_example self-sufficiency affordances
# ---------------------------------------------------------------------------

def _discover_fn():
    """Return (module, callable) for discover_bench with its ctx pre-bound.

    discover_bench takes the SDK-injected ``ctx`` as its first parameter. These
    tests exercise the payload, not the host echo, so they pass None -- which
    makes connecting_host() return None and the ``--box`` hint keep its
    <box-ip> placeholder.
    """
    import lager.mcp.tools.discover as discover_tool
    fn = discover_tool.discover_bench
    fn = getattr(fn, "fn", fn)
    return discover_tool, functools.partial(fn, None)


class TestDiscoverBenchInstrumentDetail:
    def test_instruments_surface_channels_capabilities_and_specs(self, monkeypatch):
        from lager.mcp.engine.capability_graph import build_capability_graph

        bench = BenchDefinition(
            box_id="HW-7",
            instruments=[
                InstrumentDescriptor(
                    name="psu",
                    instrument_type="rigol_dp800",
                    connection="TCPIP::1.2.3.4",
                    channels=["CH1", "CH2"],
                    capabilities=["source_power", "measure"],
                    firmware_version="1.2",
                    metadata={"max_voltage": 30.0, "max_current": 3.0},
                ),
            ],
            nets=[NetDescriptor(name="supply1", net_type="power-supply", instrument="psu", channel="CH1")],
        )
        discover_tool, fn = _discover_fn()
        monkeypatch.setattr(discover_tool, "get_bench_and_graph", lambda: (bench, build_capability_graph(bench)))

        inst = json.loads(fn())["instruments"][0]
        assert inst["channels"] == ["CH1", "CH2"]
        assert inst["capabilities"] == ["source_power", "measure"]
        assert inst["firmware_version"] == "1.2"
        assert inst["metadata"]["max_voltage"] == 30.0

    def test_instrument_empty_fields_omitted(self, monkeypatch):
        from lager.mcp.engine.capability_graph import build_capability_graph

        bench = BenchDefinition(
            instruments=[InstrumentDescriptor(name="lj", instrument_type="labjack_t7", connection="usb")],
        )
        discover_tool, fn = _discover_fn()
        monkeypatch.setattr(discover_tool, "get_bench_and_graph", lambda: (bench, build_capability_graph(bench)))

        inst = json.loads(fn())["instruments"][0]
        assert set(inst) == {"name", "type", "connection"}


class TestDiscoverBenchNotFound:
    def test_unknown_net_lists_available(self, monkeypatch):
        from lager.mcp.engine.capability_graph import build_capability_graph

        bench = BenchDefinition(
            nets=[
                NetDescriptor(name="supply1", net_type="power-supply"),
                NetDescriptor(name="uart1", net_type="uart"),
            ],
        )
        discover_tool, fn = _discover_fn()
        monkeypatch.setattr(discover_tool, "get_bench_and_graph", lambda: (bench, build_capability_graph(bench)))

        payload = json.loads(fn("does_not_exist"))
        assert "not found" in payload["error"]
        assert payload["available_nets"] == ["supply1", "uart1"]


class TestGetTestExampleNoMatch:
    def test_no_match_returns_catalog(self):
        import lager.mcp.tools.authoring as authoring
        fn = authoring.get_test_example
        fn = getattr(fn, "fn", fn)

        payload = json.loads(fn("zzz_no_such_pattern"))
        assert "No test examples" in payload["error"]
        assert len(payload["available_patterns"]) > 0
        sample = payload["available_patterns"][0]
        assert {"pattern", "description", "net_types"} <= set(sample)
