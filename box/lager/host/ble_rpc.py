# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""BLE and BluFi commands for a Box container, run on the Mac's adapter.

A Linux Box answers ``/ble/command`` and ``/blufi/command`` in its container,
next to the adapter. A Mac Box's container has no Bluetooth, so it forwards
each request body here (``lager.hostlink.ble_proxy``) and the same handlers
answer it in this process, with the Mac's checks in place
(``lager.host.darwin_ble``). Each handler accepts only its own actions.
"""
from __future__ import annotations

from flask import Flask, jsonify, request

BLE_PATH = "/v1/ble/command"
BLUFI_PATH = "/v1/blufi/command"


def install(app: Flask) -> Flask:
    """Add the two routes. The agent's token guard already covers them."""

    @app.route(BLE_PATH, methods=["POST"])
    def _hostlink_ble_command():
        from lager.http_handlers import ble

        body, status = ble.handle_command(request.get_json(silent=True))
        return jsonify(body), status

    @app.route(BLUFI_PATH, methods=["POST"])
    def _hostlink_blufi_command():
        from lager.http_handlers import blufi

        body, status = blufi.handle_command(request.get_json(silent=True))
        return jsonify(body), status

    return app
