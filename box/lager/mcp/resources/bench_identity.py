# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""MCP resource: bench identity (box_id, hostname, version)."""

from __future__ import annotations

import json

from ..server_state import get_bench


def register(mcp):
    @mcp.resource("lager://bench/identity")
    def bench_identity() -> str:
        """Box identity: ID, hostname and version."""
        bench = get_bench()
        return json.dumps(
            {
                "box_id": bench.box_id,
                "hostname": bench.hostname,
                "version": bench.version,
            },
            indent=2,
        )
