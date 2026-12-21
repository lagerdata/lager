# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""One place to stamp a tool reply with the box it came from.

A client that talks to many boxes through one session (a fleet host, a
control plane) needs every reply to say which box answered; the transport
does not tell it. The discovery tools carry ``bench.box_id``; the control
and exec tiers have no bench at hand, so they stamp the id from the box's
own file here.
"""

from __future__ import annotations

import json
from typing import Any


def box_id() -> str:
    """The box id, or ``"unknown"``; never raises, so a reply is never lost
    to an unreadable id file."""
    try:
        from ..config import get_box_id

        return get_box_id()
    except Exception:  # pragma: no cover - permission or I/O failure
        return "unknown"


#: Description fields a net still carries in the box's model. The control
#: plane syncs them through GET /bench and /nets/<name>/metadata, so the box
#: keeps them, but agents are not shown them: a bench is described by files in
#: the project's repository instead.
HIDDEN_NET_FIELDS = frozenset(
    {"purpose", "notes", "tags", "dut_connection", "test_hints"})


def agent_net(net, *, compact: bool = False) -> dict[str, Any]:
    """A net as agents see it: its model without the description fields.

    ``compact`` also drops empty values.
    """
    data = net.model_dump(exclude_none=True)
    out = {k: v for k, v in data.items() if k not in HIDDEN_NET_FIELDS}
    if compact:
        out = {k: v for k, v in out.items() if v not in ("", [], {})}
    return out


def reply(payload: dict[str, Any]) -> str:
    """Serialise ``payload`` with ``box_id`` first."""
    return json.dumps({"box_id": box_id(), **payload})


__all__ = ["HIDDEN_NET_FIELDS", "agent_net", "box_id", "reply"]
