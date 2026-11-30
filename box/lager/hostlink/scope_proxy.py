# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""A Rigol's oscilloscope daemon, for a container whose USB is on the host.

``rigol_daemons.ensure`` calls this for a Rigol on USB when the container is
started with ``LAGER_HOSTLINK=1``; a Linux Box never imports it. The host
agent starts the daemon (``lager.host.scope_rpc``) and answers with its port,
and the URL returned here reaches that port on the host, as the debug
bridge's ports are reached. Everything after that is the same WebSocket
traffic as on a Linux Box.
"""
from __future__ import annotations

ENSURE_URL = "http://localhost:8080/v1/scope/rigol/ensure"
# The agent may stop a daemon (7 s) before starting one (12 s).
_TIMEOUT_S = 30.0


def ensure(address: str, video=None) -> str:
    """WebSocket URL of the daemon the host runs for the Rigol at ``address``."""
    import requests  # not at import: rigol_daemons loads in every scope process

    from lager.measurement.scope.rigol_daemons import RigolDaemonError

    from . import tcp_forward

    try:
        resp = requests.post(ENSURE_URL, json={"address": address, "video": video},
                             timeout=_TIMEOUT_S)
    except requests.RequestException as exc:
        raise RigolDaemonError(
            "could not ask the host agent to start the oscilloscope daemon for %s: %s"
            % (address, exc)) from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {"error": resp.text}
    if not isinstance(payload, dict):
        payload = {}
    port = payload.get("port")
    if not resp.ok or not isinstance(port, int) or isinstance(port, bool) \
            or not 0 < port < 65536:
        raise RigolDaemonError(
            payload.get("error")
            or "the host agent did not start the oscilloscope daemon for %s" % address)
    # The trailing slash is required; see daemon_client.daemon_url.
    return "ws://%s:%d/" % (tcp_forward.target_host(), port)
