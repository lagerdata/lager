# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
BluFi HTTP handler for the Lager Box HTTP+WebSocket Server.

POST /blufi/command replaces the old :5000 ``blufi.py`` impl-script path
(ESP32 WiFi provisioning over BLE). Like BLE, BluFi is a box-level capability
driving the box's single Bluetooth adapter, so every action serializes under
the shared ``bt_adapter_lock`` from the ble handler — a BluFi provision and a
plain BLE scan can never race on the radio.

``BlufiClient`` runs its own internal bleak event-loop thread, so its blocking
API is safe to call from Flask worker threads. Each request builds a fresh
client and tears it down (disconnect + stop its loop thread + drop its atexit
hook) in a finally block — leaking either the thread or the atexit
registration would accumulate forever in this long-lived server process.

Provisioning can take 30s+ end to end (BLE connect + security negotiation +
target joining WiFi), so no aggressive timeouts here; the CLI/Rust clients
widen their HTTP budgets to match.
"""

import atexit
import logging
import os
import time

from flask import Flask, jsonify

from lager.http_handlers.ble import (
    BleSessionConflict,
    _timeout,
    bluez_unavailable_hint,
    bt_adapter_lock,
    require_no_ble_session,
    run_bleak,
)
from lager.http_handlers.request_body import (
    NOT_OBJECT,
    json_object_body,
    params_object,
)

logger = logging.getLogger(__name__)

_VALID_ACTIONS = (
    "scan",
    "connect",
    "provision",
    "wifi_scan",
    "status",
    "version",
    "set_mode",
    "custom_data",
)

# BluFi BLE service UUID, used to identify BluFi-capable devices in scans.
BLUFI_SERVICE_UUID = "0000ffff-0000-1000-8000-00805f9b34fb"

STA_CONN_NAMES = {
    0x00: "Connected",
    0x01: "Failed",
    0x02: "Connecting",
    0x03: "No IP",
}

OP_MODE_NAMES = {
    0x00: "NULL",
    0x01: "STA",
    0x02: "SoftAP",
    0x03: "STA+SoftAP",
}


def _connect_and_secure(params):
    """Build a BlufiClient, connect by device name, negotiate security.

    Caller must pass the returned client to _teardown() in a finally block.
    """
    from lager.blufi import BlufiClient

    device_name = params.get("device_name")
    if not device_name:
        raise ValueError("device_name is required")
    timeout = _timeout(params, 20.0)

    client = BlufiClient()
    try:
        if not client.connectByName(device_name, timeout=timeout):
            raise RuntimeError(
                "Failed to connect to '%s' within %ss" % (device_name, timeout)
            )
        client.negotiateSecurity()
    except Exception:
        _teardown(client)
        raise
    return client


def _teardown(client):
    """Disconnect and fully release a BlufiClient.

    BlufiClient starts a daemon event-loop thread and registers an atexit
    cleanup on construction; neither is released by _cleanup() alone, so a
    per-request client in a long-lived server would leak one thread and one
    atexit entry per command without this.
    """
    try:
        client._cleanup()
    except Exception:
        logger.debug("BlufiClient cleanup failed", exc_info=True)
    finally:
        try:
            atexit.unregister(client._cleanup)
        except Exception:
            pass
        loop = client._bleak_loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)


def _wifi_state(client):
    state = client.getWifiState()
    op_mode = state["opMode"]
    sta_conn = state["staConn"]
    return {
        "opMode": op_mode,
        "opModeName": OP_MODE_NAMES.get(op_mode, "Unknown(%s)" % op_mode),
        "staConn": sta_conn,
        "staConnName": STA_CONN_NAMES.get(sta_conn, "Unknown(%s)" % sta_conn),
        "softAPConn": state["softAPConn"],
    }


async def _scan_async(timeout):
    from bleak import BleakScanner

    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    devices = []
    for address, (device, adv) in found.items():
        uuids = list(adv.service_uuids or []) if adv is not None else []
        devices.append(
            {
                "name": device.name or address,
                "address": address,
                "rssi": adv.rssi if adv is not None else -100,
                "uuids": uuids,
            }
        )
    return devices


def _scan(params):
    timeout = _timeout(params, 10.0)
    name_contains = params.get("name_contains")

    devices = run_bleak(_scan_async(timeout), timeout + 20.0)

    matched = []
    for d in devices:
        has_blufi_uuid = BLUFI_SERVICE_UUID in d["uuids"]
        name_match = bool(
            name_contains and d["name"] and name_contains.lower() in d["name"].lower()
        )
        if has_blufi_uuid or name_match:
            matched.append(d)
    matched.sort(key=lambda d: (d["name"] == d["address"], d["name"]))

    return {
        "message": "Found %d BluFi device(s)" % len(matched),
        "value": {"devices": matched},
    }


def _connect(params):
    client = _connect_and_secure(params)
    try:
        client.requestVersion()
        time.sleep(0.5)
        version = client.getVersion()

        client.requestDeviceStatus()
        time.sleep(0.5)
        state = _wifi_state(client)

        value = {"device_name": params.get("device_name"), "version": version, **state}
        return {
            "message": "Connected to %s (version %s, STA: %s)"
            % (params.get("device_name"), version or "N/A", state["staConnName"]),
            "value": value,
        }
    finally:
        _teardown(client)


def _provision(params):
    from lager.blufi import OP_MODE_STA, STA_CONN_SUCCESS

    ssid = params.get("ssid")
    password = params.get("password")
    if not ssid or not password:
        raise ValueError("ssid and password are required")

    client = _connect_and_secure(params)
    try:
        client.postDeviceMode(OP_MODE_STA)
        time.sleep(0.5)
        client.postStaWifiInfo({"ssid": ssid, "pass": password})

        # Give the target time to join the network before polling status.
        time.sleep(5)
        client.requestDeviceStatus()
        time.sleep(1)
        state = _wifi_state(client)

        if state["staConn"] != STA_CONN_SUCCESS:
            # Report the provisioning outcome as a command failure so clients
            # (CLI exit code, Rust Result) see it without inspecting `value`.
            raise RuntimeError("Device connection status: %s" % state["staConnName"])
        return {
            "message": "Device connected to '%s' successfully" % ssid,
            "value": {
                "device_name": params.get("device_name"),
                "ssid": ssid,
                "staConn": state["staConn"],
                "staConnName": state["staConnName"],
                "success": True,
            },
        }
    finally:
        _teardown(client)


def _wifi_scan(params):
    scan_timeout = _timeout(params, 15.0, "scan_timeout")

    client = _connect_and_secure(params)
    try:
        client.requestDeviceScan(timeout=scan_timeout)
        networks = client.getSSIDList()
        networks = sorted(networks, key=lambda n: n.get("rssi", -100), reverse=True)
        return {
            "message": "Found %d network(s)" % len(networks),
            "value": {"device_name": params.get("device_name"), "networks": networks},
        }
    finally:
        _teardown(client)


def _status(params):
    client = _connect_and_secure(params)
    try:
        client.requestDeviceStatus()
        time.sleep(0.5)
        state = _wifi_state(client)
        return {
            "message": "Op Mode: %s, STA: %s, SoftAP: %s"
            % (state["opModeName"], state["staConnName"], state["softAPConn"]),
            "value": {"device_name": params.get("device_name"), **state},
        }
    finally:
        _teardown(client)


def _version(params):
    client = _connect_and_secure(params)
    try:
        client.requestVersion()
        time.sleep(0.5)
        version = client.getVersion()
        return {
            "message": "Firmware version: %s" % (version or "N/A"),
            "value": {"device_name": params.get("device_name"), "version": version},
        }
    finally:
        _teardown(client)


def _op_mode(value):
    """An op mode by number (0-3) or by name, e.g. "STA" or "sta+softap"."""
    if isinstance(value, bool):
        value = None
    if isinstance(value, int) and value in OP_MODE_NAMES:
        return value
    if isinstance(value, str):
        by_name = {n.lower(): m for m, n in OP_MODE_NAMES.items()}
        if value.strip().lower() in by_name:
            return by_name[value.strip().lower()]
    raise ValueError(
        "mode must be one of %s, or 0-3" % ", ".join(OP_MODE_NAMES.values())
    )


def _set_mode(params):
    op_mode = _op_mode(params.get("mode"))

    client = _connect_and_secure(params)
    try:
        client.postDeviceMode(op_mode)
        time.sleep(0.5)
        client.requestDeviceStatus()
        time.sleep(0.5)
        state = _wifi_state(client)
        # Report what the device says rather than failing on a mismatch: a
        # SoftAP mode can need more configuration before the device shows it.
        return {
            "message": "Requested op mode %s; device reports %s"
            % (OP_MODE_NAMES[op_mode], state["opModeName"]),
            "value": {
                "device_name": params.get("device_name"),
                "requested": op_mode,
                **state,
            },
        }
    finally:
        _teardown(client)


def _custom_data(params):
    raw = params.get("data")
    if not isinstance(raw, str) or not raw:
        raise ValueError("data (hex string) is required")
    try:
        data = bytes.fromhex(raw)
    except ValueError:
        raise ValueError("data must be a hex string, e.g. '0102ff'")
    if not data:
        raise ValueError("data must not be empty")
    reply_timeout = params.get("reply_timeout")
    reply_timeout = 0.0 if reply_timeout is None else float(reply_timeout)
    if not 0.0 <= reply_timeout <= 60.0:
        raise ValueError("reply_timeout must be between 0 and 60 seconds")

    client = _connect_and_secure(params)
    replies = []
    # BlufiClient only logs custom data the device sends back; collect it
    # instead. It is called from the notify thread, and list.append is safe.
    client.onCustomData = lambda reply: replies.append(bytes(reply))
    try:
        client.postCustomData(data)
        if reply_timeout:
            time.sleep(reply_timeout)
        return {
            "message": "Sent %d byte(s), received %d repl%s"
            % (len(data), len(replies), "y" if len(replies) == 1 else "ies"),
            "value": {
                "device_name": params.get("device_name"),
                "sent": len(data),
                "replies": [r.hex() for r in list(replies)],
            },
        }
    finally:
        _teardown(client)


_ACTIONS = {
    "scan": _scan,
    "connect": _connect,
    "provision": _provision,
    "wifi_scan": _wifi_scan,
    "status": _status,
    "version": _version,
    "set_mode": _set_mode,
    "custom_data": _custom_data,
}


def handle_command(data):
    """One /blufi/command request body: (response body, HTTP status).

    The Box's route answers with this, and so does the macOS host agent's
    (``lager.host.ble_rpc``) for a container whose Bluetooth is on the host.
    """
    try:
        # None is an empty body (the host agent passes get_json(silent=True)).
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return {"success": False, "error": NOT_OBJECT}, 400
        params, error = params_object(data)
        if error is not None:
            return {"success": False, "error": error}, 400
        action = data.get("action")

        if action not in _VALID_ACTIONS:
            return {
                "success": False,
                "error": "action (scan|connect|provision|wifi_scan|status"
                "|version|set_mode|custom_data) is required",
            }, 400

        if action in ("provision", "set_mode", "custom_data"):
            from . import policy_gate
            denied = policy_gate.denial(policy_gate.RESERVED_BLUFI, "write")
            if denied is not None:
                return {"success": False, **denied}, 403

        try:
            with bt_adapter_lock:
                require_no_ble_session()
                result = _ACTIONS[action](params)
        except BleSessionConflict as e:
            return {"success": False, "error": str(e)}, 409
        except ValueError as e:
            return {"success": False, "error": str(e)}, 400
        except Exception as e:
            logger.exception("[HTTP] /blufi/command %s failed", action)
            return {
                "success": False,
                "error": bluez_unavailable_hint(e) or "BluFi error: %s" % e,
            }, 502

        logger.info("[HTTP] /blufi/command %s ok", action)
        return {"success": True, "action": action, **result}, 200

    except Exception as e:
        logger.exception("[HTTP] /blufi/command unexpected error")
        return {"success": False, "error": str(e)}, 500


def register_blufi_routes(app: Flask) -> None:
    """Register the /blufi/command route on the Flask app."""

    @app.route("/blufi/command", methods=["POST"])
    def blufi_command_http():
        """
        Execute a BluFi (ESP32 WiFi provisioning over BLE) command.

        Request body:
            { "action": "scan" | "connect" | "provision" | "wifi_scan"
                        | "status" | "version" | "set_mode" | "custom_data",
              "params": { "device_name": ..., ... } }
        """
        data, error = json_object_body()
        if error is not None:
            return jsonify({"success": False, "error": error}), 400
        if os.environ.get("LAGER_HOSTLINK") == "1":
            # No Bluetooth in this container; the host agent has the adapter.
            from lager.hostlink import ble_proxy
            body, status = ble_proxy.forward("blufi", data)
        else:
            body, status = handle_command(data)
        return jsonify(body), status
