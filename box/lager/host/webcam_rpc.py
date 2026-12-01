# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Webcam streams for a Box container, run by the agent.

On a Linux Box the container runs each webcam net's stream
(``lager.automation.webcam``). Where the container cannot see cameras, its
stand-in (``lager.hostlink.webcam_proxy``) sends each call here and the same
service runs in this process, against this Mac's cameras
(``lager.host.darwin_webcam``).

Only the service's own calls are accepted, only for a webcam net saved on
this Box, and with values a stream can be started with.
"""
from __future__ import annotations

import logging
import re

from flask import Flask, jsonify, request

from lager.hostlink import protocol

logger = logging.getLogger(__name__)

CALL_PATH = "/v1/webcam/call"

# A host name or address as a viewer's URL carries it. It is written into
# the stream's generated script, so nothing else gets through.
_HOST = re.compile(r"^[A-Za-z0-9.:\[\]-]{1,253}$")
# What a stream records about who started it.
_LABEL = re.compile(r"^[\w .@+-]{1,128}$")


class _Refused(ValueError):
    pass


UNEXPECTED = ("the webcam call failed on this Mac; the Lager host agent's log "
              "has the reason")


def _message(exc):
    return exc.args[0] if exc.args and isinstance(exc.args[0], str) else UNEXPECTED


def _webcam_net(name):
    """The saved webcam net called ``name``; refused if there is none."""
    from lager.nets.net import Net

    if isinstance(name, str):
        for rec in Net.get_local_nets():
            if rec.get("name") == name and rec.get("role") == "webcam":
                return rec
    raise _Refused("No webcam net called %r is saved on this Box." % (name,))


def _host(value):
    if not isinstance(value, str) or not _HOST.match(value):
        raise _Refused("Not a host name a stream URL can carry.")
    return value


def _label(value):
    if value is None:
        return None
    if not isinstance(value, str) or not _LABEL.match(value):
        raise _Refused("Not a label a stream can record.")
    return value


def _saved_device(rec):
    """The device a net was created with, as the Box's command route reads it."""
    device = rec.get("pin")
    if not device:
        raise _Refused("Net '%s' does not have a video device configured." % rec["name"])
    device = str(device)
    return device if device.startswith("/dev/") else "/dev/" + device


def _start(net_name, box_ip, source=None, started_by=None):
    from lager.automation.webcam import service
    from lager.devices import video_id

    rec = _webcam_net(net_name)
    host, source, started_by = _host(box_ip), _label(source), _label(started_by)
    device = video_id.resolve_video_device(rec.get("address"), _saved_device(rec))
    return service.start_stream(rec["name"], device, host,
                                source=source, started_by=started_by)


def _stop(net_name):
    from lager.automation.webcam import service

    return service.stop_stream(_webcam_net(net_name)["name"])


def _info(net_name, box_ip):
    from lager.automation.webcam import service

    return service.get_stream_info(_webcam_net(net_name)["name"], _host(box_ip))


def _active():
    from lager.automation.webcam import service

    return service.get_active_streams()


def _rename(old_name, new_name):
    from lager.automation.webcam import service

    # Called after the net itself was renamed, so the new name is the saved one.
    if not isinstance(old_name, str):
        raise _Refused("The old name must be a string.")
    return service.rename_stream(old_name, _webcam_net(new_name)["name"])


_METHODS = {"start": _start, "stop": _stop, "info": _info, "active": _active,
            "rename": _rename}


def install(app: Flask) -> Flask:
    """Add the webcam route. The agent's token guard already covers it."""

    @app.route(CALL_PATH, methods=["POST"])
    def _hostlink_webcam_call():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("method") not in _METHODS:
            return jsonify(protocol.error_body(
                protocol.ERR_BAD_REQUEST, "Body must name a webcam method.")), 400
        kwargs = data.get("kwargs") or {}
        if not isinstance(kwargs, dict) or not all(isinstance(k, str) for k in kwargs):
            return jsonify(protocol.error_body(
                protocol.ERR_BAD_REQUEST, "kwargs must be an object.")), 400
        method = data["method"]
        try:
            result = _METHODS[method](**kwargs)
        except _Refused as exc:
            return jsonify(protocol.error_body(protocol.ERR_BAD_REQUEST, _message(exc))), 400
        except TypeError:
            logger.info("webcam %s: arguments %s refused", method, sorted(kwargs))
            return jsonify(protocol.error_body(
                protocol.ERR_BAD_REQUEST, "Wrong arguments for webcam %s." % method)), 400
        except RuntimeError as exc:
            # Messages written for the user: the stream service's, and the
            # camera lookup's (VideoDeviceNotFound), which lists this Mac's
            # cameras. The container raises them as RuntimeError.
            logger.info("webcam %s failed: %s: %s", method, type(exc).__name__, exc)
            return jsonify({"error": _message(exc), "type": type(exc).__name__}), 500
        except Exception:  # anything else: the detail stays in the agent's log
            logger.exception("webcam %s failed", method)
            return jsonify({"error": UNEXPECTED, "type": "RuntimeError"}), 500
        return jsonify({"result": result})

    return app
