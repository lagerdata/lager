# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""BLE and BluFi commands, for a container with no Bluetooth of its own.

The Box's ``/ble/command`` and ``/blufi/command`` routes hand each request
body here when the container is started with ``LAGER_HOSTLINK=1``; a Linux
Box never imports this. The body goes to the agent through the relay on
``localhost:8080`` (``lager.host.ble_rpc``), which answers it with the same
handlers on the Mac's adapter, and its answer and status come back as they
are.
"""
from __future__ import annotations

URLS = {
    "ble": "http://localhost:8080/v1/ble/command",
    "blufi": "http://localhost:8080/v1/blufi/command",
}
# Longer than any one command takes: a scan may run 300 s, a session poll or
# a provision waits on the device.
_TIMEOUT_S = 360.0


def forward(kind, data):
    """(response body, HTTP status) for one request body."""
    import requests  # not at import: the handlers load in the Box's server

    try:
        resp = requests.post(URLS[kind], json=data, timeout=_TIMEOUT_S)
    except requests.RequestException as exc:
        return {"success": False,
                "error": "Could not reach the host agent for Bluetooth: %s" % exc}, 502
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return {"success": False,
                "error": "The host agent gave no answer to the Bluetooth command."}, 502
    return body, resp.status_code
