# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Rigol oscilloscope daemons for a Box container, started by the agent.

On a Linux Box the container starts one oscilloscope daemon per Rigol
(``lager.measurement.scope.rigol_daemons``), and the daemon holds the scope's
USB-TMC interface. Where the container has no USB, it asks here instead: the
same ``rigol_daemons.ensure`` runs in this process with the daemon built for
this Mac, and the container connects to the port it returns.

Only a Rigol USB address is accepted, and only the capture card forms a net
can name. A daemon listens on this Mac only, as the PicoScope daemon does.
"""
from __future__ import annotations

import logging
import os
import re
import stat
from urllib.parse import urlparse

from flask import Flask, jsonify, request

from lager.hostlink import protocol

logger = logging.getLogger(__name__)

ENSURE_PATH = "/v1/scope/rigol/ensure"
# Where the installer built the daemon; set in the agent's launchd job.
HOST_DAEMON_ENV = "LAGER_HOST_SCOPE_DAEMON"
LOOPBACK = "127.0.0.1"

# What a net names as its capture card (rigol_daemons.capture_spec): a USB
# port path, a video device, or the scope's own screen.
_VIDEO = re.compile(r"^(usb:[0-9]{1,3}-[0-9]{1,3}(\.[0-9]{1,3}){0,6}|/dev/video[0-9]{1,3}|screen)$")

NOT_INSTALLED = (
    "the oscilloscope daemon is not installed on this Mac; run `lager install` "
    "again without --skip-picoscope to build it")
UNEXPECTED = ("the oscilloscope daemon could not be started; the Lager host "
              "agent's log on this Mac has the reason")


def private_state_dir(base: str = "/tmp") -> str:
    """Where this Mac's Rigol daemons keep their state, log and socket.

    Not the Box's ``tempfile.gettempdir()``: under launchd that is the
    user's ``/var/folders/.../T``, which makes a daemon's socket path longer
    than the 104 bytes macOS allows, and the daemon exits at start. A short
    folder of this user's own, refused if anyone else could write to it.
    """
    from lager.measurement.scope.rigol_daemons import RigolDaemonError

    path = os.path.join(base, "lager-scope-%d" % os.getuid())
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() \
            or info.st_mode & 0o077:
        raise RigolDaemonError(
            "%s is not a folder only this user can use; remove it and try again" % path)
    return path


def _bad_request(message):
    return jsonify(protocol.error_body(protocol.ERR_BAD_REQUEST, message)), 400


def install(app: Flask, daemon_binary=None, state_dir=None) -> Flask:
    """Add the Rigol route. The agent's token guard already covers it.

    ``daemon_binary`` is the daemon the installer built, and ``state_dir``
    the function that names the daemons' state folder (the agent passes
    ``private_state_dir``). The daemons this starts listen on loopback
    whatever the agent's environment says.
    """
    from lager.measurement.scope import rigol_daemons

    if state_dir is not None:
        rigol_daemons.state_dir = state_dir
    if daemon_binary:
        os.environ[rigol_daemons.DAEMON_BINARY_ENV] = daemon_binary
    os.environ["LAGER_SCOPE_DATA_BIND"] = LOOPBACK

    @app.route(ENSURE_PATH, methods=["POST"])
    def _hostlink_scope_rigol_ensure():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return _bad_request("Body must be a JSON object.")
        address, video = data.get("address"), data.get("video")
        if not isinstance(address, str) or not rigol_daemons.is_usb_address(address):
            return _bad_request("Only a Rigol USB address is started here.")
        if video is not None and (not isinstance(video, str) or not _VIDEO.fullmatch(video)):
            return _bad_request("Not a capture card a net can name.")
        binary = os.environ.get(rigol_daemons.DAEMON_BINARY_ENV,
                                rigol_daemons.DEFAULT_DAEMON_BINARY)
        if not os.access(binary, os.X_OK):
            return jsonify({"error": NOT_INSTALLED, "type": "RigolDaemonError"}), 500
        try:
            url = rigol_daemons.ensure(address, video)
        except rigol_daemons.RigolDaemonError as exc:
            # Messages ensure() writes for the user: which scope, and its log.
            logger.info("scope daemon for %s: %s", address, exc)
            message = exc.args[0] if exc.args and isinstance(exc.args[0], str) else UNEXPECTED
            return jsonify({"error": message, "type": "RigolDaemonError"}), 500
        except Exception:  # anything else: the detail stays in the agent's log
            logger.exception("scope daemon for %s", address)
            return jsonify({"error": UNEXPECTED, "type": "RigolDaemonError"}), 500
        return jsonify({"port": urlparse(url).port})

    return app
