# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""What a script on the box can read about its bench: the DUT and each net.

The box keeps a description of the device under test (``lager dut edit``,
stored in ``/etc/lager/bench.json``) and per-net metadata (``purpose``,
``dut_connection`` and ``test_hints`` from ``lager nets describe``, plus
``bench.json`` overrides). ``GET /bench`` serves the same data to a client.
This module gives a ``lager python`` script typed, read-only access to it::

    from lager import bench

    dut = bench.dut()                 # the active DUT
    print(dut.name, dut.mcu, dut.firmware)

    vdd = bench.net('VDD')            # or Net.metadata('VDD')
    for hint in vdd.test_hints:
        print('hint:', hint)
    limit = vdd.safety_limits.max_voltage if vdd.safety_limits else None

Every value is a frozen dataclass, and lists are tuples, so a script cannot
change the bench description by accident. Reads come from the files on disk
and are re-read when a file changes.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "DocRef",
    "SubSystem",
    "DutContext",
    "SafetyLimits",
    "NetMetadata",
    "dut",
    "duts",
    "net",
    "nets",
]

#: Where the box keeps the saved nets and the bench description. Module
#: attributes so a test can point them at other files.
SAVED_NETS_PATH = "/etc/lager/saved_nets.json"
BENCH_JSON_PATH = "/etc/lager/bench.json"


@dataclass(frozen=True)
class DocRef:
    """A document about the DUT: a schematic, datasheet or firmware reference."""

    title: str
    kind: str = "other"
    url: Optional[str] = None
    repo_path: Optional[str] = None
    external_id: Optional[str] = None
    external_url: Optional[str] = None
    pages: Optional[str] = None
    notes: Optional[str] = None


@dataclass(frozen=True)
class SubSystem:
    """A part of the DUT (a power rail, a radio, ...) and the nets that reach it."""

    name: str
    summary: str = ""
    nets: Tuple[str, ...] = ()
    doc_refs: Tuple[DocRef, ...] = ()


@dataclass(frozen=True)
class DutContext:
    """The device under test, as ``lager dut show`` describes it.

    A box with no DUT description gives one with an empty ``name``.
    """

    name: str = ""
    active: bool = True
    board_profile: Optional[str] = None
    firmware: Optional[str] = None
    purpose: str = ""
    summary: str = ""
    mcu: Optional[str] = None
    key_peripherals: Tuple[str, ...] = ()
    schematic_refs: Tuple[DocRef, ...] = ()
    datasheet_refs: Tuple[DocRef, ...] = ()
    firmware_refs: Tuple[DocRef, ...] = ()
    extra_docs: Tuple[DocRef, ...] = ()
    subsystems: Tuple[SubSystem, ...] = ()


@dataclass(frozen=True)
class SafetyLimits:
    """The limits the box enforces on a net: it refuses a setpoint above them.

    These are the ``safety_limits`` in the net's saved record, tightened by a
    bench policy's signed limits when one is in force. They can differ from
    what ``GET /bench`` lists, which shows only ``bench.json`` overrides.
    ``allow_destructive=False`` means the box refuses flash and erase.
    """

    max_voltage: Optional[float] = None
    max_current: Optional[float] = None
    max_power: Optional[float] = None
    allow_destructive: Optional[bool] = None
    notes: Optional[str] = None


@dataclass(frozen=True)
class NetMetadata:
    """What the bench says about one net, beyond how to drive it."""

    name: str
    net_type: str
    roles: Tuple[str, ...] = ()
    aliases: Tuple[str, ...] = ()
    purpose: str = ""
    dut_connection: str = ""
    test_hints: Tuple[str, ...] = ()
    notes: str = ""
    tags: Tuple[str, ...] = ()
    instrument: str = ""
    channel: str = ""
    safety_limits: Optional[SafetyLimits] = None
    safe_state: Optional[str] = None
    params: Dict[str, Any] = field(default_factory=dict, compare=False, hash=False)


# ------------------------------- loading --------------------------------

_lock = threading.Lock()
_cache: Dict[str, Any] = {"key": None, "duts": (), "nets": ()}


def _stamp(path: str) -> Tuple[str, Optional[float], Optional[int]]:
    try:
        st = os.stat(path)
        return (path, st.st_mtime, st.st_size)
    except OSError:
        return (path, None, None)


def _doc(ref: Any) -> DocRef:
    return DocRef(title=ref.title, kind=ref.kind, url=ref.url, repo_path=ref.repo_path,
                  external_id=ref.external_id, external_url=ref.external_url,
                  pages=ref.pages, notes=ref.notes)


def _dut(model: Any) -> DutContext:
    return DutContext(
        name=model.name,
        active=model.active,
        board_profile=model.board_profile,
        firmware=model.firmware,
        purpose=model.purpose,
        summary=model.summary,
        mcu=model.mcu,
        key_peripherals=tuple(model.key_peripherals),
        schematic_refs=tuple(_doc(r) for r in model.schematic_refs),
        datasheet_refs=tuple(_doc(r) for r in model.datasheet_refs),
        firmware_refs=tuple(_doc(r) for r in model.firmware_refs),
        extra_docs=tuple(_doc(r) for r in model.extra_docs),
        subsystems=tuple(
            SubSystem(name=s.name, summary=s.summary, nets=tuple(s.nets),
                      doc_refs=tuple(_doc(r) for r in s.doc_refs))
            for s in model.subsystems),
    )


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _limits(raw: Any) -> Optional[SafetyLimits]:
    if not isinstance(raw, dict) or not raw:
        return None
    destructive = raw.get("allow_destructive")
    notes = raw.get("notes")
    return SafetyLimits(
        max_voltage=_number(raw.get("max_voltage")),
        max_current=_number(raw.get("max_current")),
        max_power=_number(raw.get("max_power")),
        allow_destructive=destructive if isinstance(destructive, bool) else None,
        notes=notes if isinstance(notes, str) else None,
    )


def _enforced_limits(name: str, saved: Optional[Dict[str, Any]]) -> Optional[SafetyLimits]:
    """What ``lager.safety`` enforces: saved limits, tightened by the policy."""
    try:
        from . import policy
        merged = policy.effective_limits(name, saved)
    except Exception:  # no policy module or an unreadable policy: the saved limits stand
        merged = saved
    return _limits(merged)


def _net(model: Any, saved_limits: Optional[Dict[str, Any]] = None) -> NetMetadata:
    return NetMetadata(
        name=model.name,
        net_type=model.net_type,
        roles=tuple(model.roles),
        aliases=tuple(model.aliases),
        purpose=model.purpose,
        dut_connection=model.dut_connection,
        test_hints=tuple(model.test_hints),
        notes=model.notes,
        tags=tuple(model.tags),
        instrument=model.instrument,
        channel=str(model.channel),
        safety_limits=_enforced_limits(model.name, saved_limits),
        safe_state=getattr(model, "safe_state", None),
        params=dict(model.params or {}),
    )


def _saved_limits(path: str) -> Dict[str, Dict[str, Any]]:
    """``{net name: saved safety_limits}`` from the saved-nets file."""
    import json
    try:
        with open(path) as f:
            records = json.load(f)
    except (OSError, ValueError):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for rec in records if isinstance(records, list) else []:
        if isinstance(rec, dict) and isinstance(rec.get("safety_limits"), dict):
            out.setdefault(str(rec.get("name") or ""), rec["safety_limits"])
    return out


def _from_definition(definition: Any, saved_limits: Dict[str, Dict[str, Any]]
                     ) -> Tuple[Tuple[DutContext, ...], Tuple[NetMetadata, ...]]:
    return (tuple(_dut(d) for d in definition.dut_slots),
            tuple(_net(n, saved_limits.get(n.name)) for n in definition.nets))


def _load() -> Tuple[Tuple[DutContext, ...], Tuple[NetMetadata, ...]]:
    """The DUTs and nets, re-read when either file changes."""
    key = (_stamp(SAVED_NETS_PATH), _stamp(BENCH_JSON_PATH))
    with _lock:
        if _cache["key"] == key:
            return _cache["duts"], _cache["nets"]
    from .mcp.engine.bench_loader import load_from_files
    definition = load_from_files(saved_nets_path=SAVED_NETS_PATH,
                                 bench_json_path=BENCH_JSON_PATH)
    duts_, nets_ = _from_definition(definition, _saved_limits(SAVED_NETS_PATH))
    with _lock:
        _cache.update(key=key, duts=duts_, nets=nets_)
    return duts_, nets_


# -------------------------------- reads ---------------------------------

def duts() -> List[DutContext]:
    """Every DUT the bench describes, in ``bench.json`` order."""
    return list(_load()[0])


def dut(name: Optional[str] = None) -> DutContext:
    """The DUT called ``name``, or the active DUT when no name is given.

    With no name and no DUT description on the box, returns an empty
    ``DutContext`` (its ``name`` is ``""``). A name the bench does not
    describe raises ``LookupError``.
    """
    all_duts = _load()[0]
    if name is not None:
        for d in all_duts:
            if d.name == name:
                return d
        known = ", ".join(d.name for d in all_duts) or "none"
        raise LookupError(f"no DUT named {name!r} on this bench (known: {known})")
    for d in all_duts:
        if d.active:
            return d
    return all_duts[0] if all_duts else DutContext()


def nets() -> List[NetMetadata]:
    """The metadata of every saved net."""
    return list(_load()[1])


def net(name: str) -> NetMetadata:
    """The metadata of the net called ``name`` (or with ``name`` as an alias).

    A name the box does not have raises ``InvalidNetError``, as ``Net.get``
    does.
    """
    all_nets = _load()[1]
    for n in all_nets:
        if n.name == name:
            return n
    for n in all_nets:
        if name in n.aliases:
            return n
    from .nets.net import InvalidNetError
    raise InvalidNetError(name)
