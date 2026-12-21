# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""What a script on the box can read about its nets.

``lager.bench`` gives a ``lager python`` script typed, read-only access to the
saved nets: how each is wired, and the safety limits the box enforces on it::

    from lager import bench

    vdd = bench.net('VDD')            # or Net.metadata('VDD')
    print(vdd.net_type, vdd.instrument, vdd.channel)
    limit = vdd.safety_limits.max_voltage if vdd.safety_limits else None

Every value is a frozen dataclass, and lists are tuples, so a script cannot
change a net by accident. Reads come from the files on disk and are re-read
when a file changes.

It describes wiring, not purpose: what a net does on the DUT is described by
files in the project's repository.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "SafetyLimits",
    "NetMetadata",
    "net",
    "nets",
]

#: Where the box keeps the saved nets and the bench description. Module
#: attributes so a test can point them at other files.
SAVED_NETS_PATH = "/etc/lager/saved_nets.json"
BENCH_JSON_PATH = "/etc/lager/bench.json"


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
    """How one net is wired, and the limits the box enforces on it."""

    name: str
    net_type: str
    roles: Tuple[str, ...] = ()
    aliases: Tuple[str, ...] = ()
    instrument: str = ""
    channel: str = ""
    safety_limits: Optional[SafetyLimits] = None
    safe_state: Optional[str] = None
    params: Dict[str, Any] = field(default_factory=dict, compare=False, hash=False)


# ------------------------------- loading --------------------------------

_lock = threading.Lock()
_cache: Dict[str, Any] = {"key": None, "nets": ()}


def _stamp(path: str) -> Tuple[str, Optional[float], Optional[int]]:
    try:
        st = os.stat(path)
        return (path, st.st_mtime, st.st_size)
    except OSError:
        return (path, None, None)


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


def _load() -> Tuple[NetMetadata, ...]:
    """The nets, re-read when either file changes."""
    key = (_stamp(SAVED_NETS_PATH), _stamp(BENCH_JSON_PATH))
    with _lock:
        if _cache["key"] == key:
            return _cache["nets"]
    from .mcp.engine.bench_loader import load_from_files
    definition = load_from_files(saved_nets_path=SAVED_NETS_PATH,
                                 bench_json_path=BENCH_JSON_PATH)
    saved_limits = _saved_limits(SAVED_NETS_PATH)
    nets_ = tuple(_net(n, saved_limits.get(n.name)) for n in definition.nets)
    with _lock:
        _cache.update(key=key, nets=nets_)
    return nets_


# -------------------------------- reads ---------------------------------

def nets() -> List[NetMetadata]:
    """Every saved net."""
    return list(_load())


def net(name: str) -> NetMetadata:
    """The net called ``name`` (or with ``name`` as an alias).

    A name the box does not have raises ``InvalidNetError``, as ``Net.get``
    does.
    """
    all_nets = _load()
    for n in all_nets:
        if n.name == name:
            return n
    for n in all_nets:
        if name in n.aliases:
            return n
    from .nets.net import InvalidNetError
    raise InvalidNetError(name)
