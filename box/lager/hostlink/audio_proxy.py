# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Microphone capture, for a container that cannot see the microphone.

Stand-ins for the two places ``lager.automation.audio.capture`` starts
``arecord``, used when the container is started with ``LAGER_HOSTLINK=1``; a
Linux Box never imports this. A "process" here is a recording the agent runs
(``lager.host.audio_rpc``), reached through the relay on ``localhost:8080``, so
the windowing, settling and measuring above it are the Linux Box's own.

The agent finds a net's microphone from the saved net, so what stands in for
the ALSA card number is the net's name.
"""
from __future__ import annotations

import base64
import io

from ..exceptions import AudioBackendError

CALL_URL = "http://localhost:8080/v1/audio/call"
# The longest one call waits: a read holds on until its audio has been recorded.
_TIMEOUT_S = 75.0


def _call(method, **kwargs):
    import requests  # not at import: the audio package loads in many processes

    try:
        resp = requests.post(CALL_URL, json={"method": method, "kwargs": kwargs},
                             timeout=_TIMEOUT_S)
    except requests.RequestException as exc:
        raise AudioBackendError(
            "Could not reach the host agent for the microphone: %s" % exc) from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {"error": resp.text}
    if not isinstance(payload, dict):
        payload = {}
    if not resp.ok:
        raise AudioBackendError(
            payload.get("error") or "The host agent refused the microphone call.")
    return payload.get("result")


def card(net_config: dict) -> dict:
    """The microphone of a saved audio net, as the agent sees it now."""
    name = net_config.get("name")
    found = _call("probe", net_name=name)
    # An agent from before these were added sends no vendor and product ID.
    return {"card": name, "id": found["id"],
            "vid": found.get("vid"), "pid": found.get("pid")}


class _Samples:
    def __init__(self, session):
        self._session = session

    def read(self, size):
        data = b""
        # The agent hands out at most a second at a time.
        while len(data) < size:
            piece = base64.b64decode(_call(
                "read", session=self._session, size=min(size - len(data), 96000))["pcm"])
            if not piece:
                break
            data += piece
        return data

    def close(self):
        pass


class Recording:
    """What ``capture.windows`` expects of an ``arecord`` process."""

    def __init__(self, net_name, seconds):
        self._session = _call("open", net_name=net_name, seconds=seconds)["session"]
        self.stdout = _Samples(self._session)
        # Failures arrive as exceptions from the calls, not as text here.
        self.stderr = io.BytesIO(b"")
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        if self.returncode is not None:
            return
        self.returncode = 0
        try:
            _call("close", session=self._session)
        except AudioBackendError:
            pass  # the agent closes it by itself when its time is up

    def wait(self, timeout=None):
        self.kill()
        return self.returncode


def argv(net_name, seconds):
    return [net_name, seconds]


def spawn(args):
    return Recording(*args)
