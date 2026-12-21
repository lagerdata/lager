# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""MCP resource: the full netlist."""

from __future__ import annotations

import json

from ..server_state import get_bench
from ..tools._payload import agent_net


def register(mcp):
    @mcp.resource("lager://bench/netlist")
    def bench_netlist() -> str:
        """All nets on the bench with type, roles, instrument, and limits."""
        bench = get_bench()
        nets = [agent_net(n, compact=True) for n in bench.nets]
        return json.dumps(nets, indent=2)
