# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Microphone capture for a Box container, run by the agent.

On a Linux Box the container records with ``arecord``. Where it cannot see the
microphone, its stand-in (``lager.hostlink.audio_proxy``) opens a capture here
and reads it a piece at a time; the measuring stays in the container, which
runs the same code on both. The link's relay returns whole responses, hence
the pieces rather than one long stream.

Only for an audio net saved on this Box, for no longer than a Linux Box
allows, and only so many captures at once.
"""
from __future__ import annotations

import base64
import logging
import secrets
import threading

from flask import Flask, jsonify, request

from lager.hostlink import protocol

from . import darwin_audio

logger = logging.getLogger(__name__)

CALL_PATH = "/v1/audio/call"

# The longest measurement (60 s) plus the capture's settle time, rounded up.
MAX_SECONDS = 62
MAX_READ_BYTES = darwin_audio.RATE * darwin_audio.SAMPLE_BYTES  # one second
MAX_SESSIONS = 8

UNEXPECTED = ("the microphone call failed on this Mac; the Lager host agent's log "
              "has the reason")

_sessions = {}
_lock = threading.Lock()


class _Refused(ValueError):
    pass


def _audio_net(name):
    """The saved audio net called ``name``; refused if there is none."""
    from lager.nets.net import Net

    if isinstance(name, str):
        for rec in Net.get_local_nets():
            if rec.get("name") == name and rec.get("role") == "audio":
                return rec
    raise _Refused("No audio net called %r is saved on this Box." % (name,))


def _int(value, low, high, what):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _Refused("%s must be a whole number from %d to %d." % (what, low, high))
    return value


def _probe(net_name):
    return darwin_audio.resolve(_audio_net(net_name).get("address"))


def _open(net_name, seconds):
    seconds = _int(seconds, 1, MAX_SECONDS, "seconds")
    card = _probe(net_name)
    with _lock:
        for key in [k for k, capture in _sessions.items() if capture.closed]:
            del _sessions[key]
        if len(_sessions) >= MAX_SESSIONS:
            raise _Refused("Too many recordings are running on this Box.")
        session = secrets.token_hex(16)
        _sessions[session] = darwin_audio.Capture(card["card"], card["id"], seconds)
    return {"session": session}


def _session(session):
    with _lock:
        capture = _sessions.get(session) if isinstance(session, str) else None
    if capture is None:
        raise _Refused("That recording has ended.")
    return capture


def _read(session, size):
    size = _int(size, 1, MAX_READ_BYTES, "size")
    data = _session(session).read(size)
    return {"pcm": base64.b64encode(data).decode("ascii")}


def _close(session):
    with _lock:
        capture = _sessions.pop(session, None) if isinstance(session, str) else None
    if capture is not None:
        capture.close()
    return True


_METHODS = {"probe": _probe, "open": _open, "read": _read, "close": _close}


def install(app: Flask) -> Flask:
    """Add the audio route. The agent's token guard already covers it."""

    @app.route(CALL_PATH, methods=["POST"])
    def _hostlink_audio_call():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("method") not in _METHODS:
            return jsonify(protocol.error_body(
                protocol.ERR_BAD_REQUEST, "Body must name an audio method.")), 400
        kwargs = data.get("kwargs") or {}
        if not isinstance(kwargs, dict) or not all(isinstance(k, str) for k in kwargs):
            return jsonify(protocol.error_body(
                protocol.ERR_BAD_REQUEST, "kwargs must be an object.")), 400
        method = data["method"]
        try:
            result = _METHODS[method](**kwargs)
        except _Refused as exc:
            return jsonify(protocol.error_body(protocol.ERR_BAD_REQUEST, exc.args[0])), 400
        except TypeError:
            logger.info("audio %s: arguments %s refused", method, sorted(kwargs))
            return jsonify(protocol.error_body(
                protocol.ERR_BAD_REQUEST, "Wrong arguments for audio %s." % method)), 400
        except darwin_audio.MicrophoneError as exc:
            logger.info("audio %s failed: %s", method, exc)
            return jsonify({"error": exc.args[0], "type": "AudioBackendError"}), 500
        except Exception:  # anything else: the detail stays in the agent's log
            logger.exception("audio %s failed", method)
            return jsonify({"error": UNEXPECTED, "type": "AudioBackendError"}), 500
        return jsonify({"result": result})

    return app
