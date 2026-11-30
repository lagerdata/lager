# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Webcam streams, for a container that cannot see the cameras.

Stand-ins for ``lager.automation.webcam``'s functions, used when the
container is started with ``LAGER_HOSTLINK=1``; a Linux Box never imports
this. Each call goes to the agent through the relay on ``localhost:8080``
(``lager.host.webcam_rpc``), which runs the same service against the Mac's
cameras. The agent finds a net's camera from the saved net, so the device
the caller passes is not sent.

A stream listens on the host, so its port is reached at the agent's host
name, as the debug bridge's ports are.
"""
from __future__ import annotations

CALL_URL = "http://localhost:8080/v1/webcam/call"
# Starting waits up to a second for the stream, plus a camera's first open.
_TIMEOUT_S = 30.0


def _call(method, **kwargs):
    import requests  # not at import: the webcam package loads in many processes

    try:
        resp = requests.post(CALL_URL, json={"method": method, "kwargs": kwargs},
                             timeout=_TIMEOUT_S)
    except requests.RequestException as exc:
        raise RuntimeError("Could not reach the host agent for the webcam: %s" % exc) from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {"error": resp.text}
    if not isinstance(payload, dict):
        payload = {}
    if not resp.ok:
        raise RuntimeError(payload.get("error") or "The host agent refused the webcam call.")
    return payload.get("result")


def start_stream(net_name, video_device=None, box_ip="localhost",
                 source=None, started_by=None):
    return _call("start", net_name=net_name, box_ip=box_ip,
                 source=source, started_by=started_by)


def stop_stream(net_name):
    return bool(_call("stop", net_name=net_name))


def get_stream_info(net_name, box_ip):
    return _call("info", net_name=net_name, box_ip=box_ip)


def get_active_streams():
    return list(_call("active") or [])


def rename_stream(old_name, new_name):
    return bool(_call("rename", old_name=old_name, new_name=new_name))


def stream_host():
    """Where this container reaches a stream's port: the host."""
    from . import tcp_forward

    return tcp_forward.target_host()
