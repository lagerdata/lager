# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
USB HTTP handlers for the Lager Box HTTP+WebSocket Server.

- POST /usb/command — hub-port control
  (enable/disable/toggle/state/cycle/recover).
  Mirrors the supply/battery fast-path: the CLI POSTs here on port 9000
  instead of uploading a Python script to :5000/python, avoiding the
  subprocess+import cost per call. The hub drivers (Acroname BrainStem,
  YKUSH, Plugable) open the hub fresh per operation and release it immediately
  (see automation/usb_hub/) so no process pins the exclusive USB claim;
  they cache discovery metadata to keep each open cheap.
- GET /usb/devices — lightweight sysfs USB bus enumeration (lsusb-like),
  safe to poll frequently: no exclusive device access, no VISA scan.
- POST /usb/dfu — run dfu-util on the box (list / download / detach),
  so USB-DFU flashing needs no host-side tooling.

Unlike supply/battery, USB drivers do not use pyvisa, so this handler
does not delegate to hardware_service.py.
"""
import base64
import binascii
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading

from flask import Flask, jsonify, request

from lager import (
    DeviceNotFoundError,
    HubOperationTimeout,
    LibraryMissingError,
    PortStateError,
    USBBackendError,
)
from lager.automation import usb_hub
from lager.automation.usb_hub import usb_net
from lager.util import self_restart as _self_restart
from lager.util.self_restart import restarting_message
from lager.util.device_lock import DeviceLockError
from lager.util.usb_sysfs import enumerate_usb_devices

from . import policy_gate
from .request_body import json_object_body, params_object
from .bench_fault import fault_body

logger = logging.getLogger(__name__)

_VALID_ACTIONS = ("enable", "disable", "toggle", "state", "cycle", "recover")

# Actions that take an off_time argument. Kept as a set rather than branching on
# the action name at the call site so adding one is a single-line change.
_ACTIONS_WITH_OFF_TIME = ("cycle",)

# The bench-policy action for each USB action. A toggle or a recover can turn
# a port on, so they count as a cycle; only `state` reads.
_USB_POLICY_ACTIONS = {
    "enable": "enable", "disable": "disable", "toggle": "cycle",
    "cycle": "cycle", "recover": "cycle", "state": None,
}

# Per-service cooldown stamp for the shared self-restart (box_http_server runs
# under start-services.sh's `while true` supervisor, like hardware_service).
_BHS_SELF_RESTART_STAMP = "/tmp/lager-box-http-server-self-restart"


def _usb_net_address(netname):
    """Best-effort VISA-style address for a USB net, for the sysfs-gated
    self-restart check. None if it can't be resolved."""
    try:
        from lager.automation.usb_hub.dispatcher import _load_net_definitions
        return (_load_net_definitions().get(netname) or {}).get("address")
    except Exception:
        return None


def _driver_holds_usb_context(netname):
    """Can this net's driver even HAVE an orphaned USB context?

    Best-effort and fails safe: anything unresolvable answers True, which is
    today's behaviour. Only a driver that positively declares otherwise is
    exempted.
    """
    try:
        from lager.automation.usb_hub.dispatcher import (
            _controller_for, _load_net_definitions,
        )
        info = (_load_net_definitions().get(netname) or {})
        controller = _controller_for(info)
        return bool(getattr(controller, "holds_usb_context_between_ops", True))
    except Exception:
        return True


def _self_restart_if_wedged(netname, action, exc):
    """If a USB op failed because the device is unreachable but the device is
    still on the bus (sysfs), this process's USB/HID context is wedged after a
    re-enumeration — exit so the supervisor respawns box_http_server with a
    clean context. No-op when the device is genuinely absent or in cooldown.

    Returns True when a restart is scheduled. The exit comes a beat later, so
    the caller answers with ``restarting_message`` first: exiting at once
    dropped the connection, and the client read "cannot reach box" over a
    recovery that was already under way.

    Skipped entirely for a driver that opens and closes inside every call.
    Restarting repairs exactly one thing: a USB handle this process orphaned
    across a re-enumeration. A driver that keeps no handle has none to orphan,
    so the restart cannot help — it only drops every other in-flight operation
    the service is holding, including UART sessions and running scripts.
    """
    if not _driver_holds_usb_context(netname):
        logger.warning(
            "[HTTP] usb %s %s: not self-restarting — this driver holds no USB "
            "context between operations, so a respawn cannot reach it. Cause: %s",
            action, netname, exc,
        )
        return False
    address = _usb_net_address(netname)
    if not address:
        return False
    return bool(_self_restart.self_restart_after_reply(
        address, f"usb {action} {netname}", service="box_http_server",
        stamp_path=_BHS_SELF_RESTART_STAMP))


def _self_restart_on_hung_hub(lock_key):
    """Same wedge, other shape: the driver call never returned.

    Wired into the driver layer (``usb_net.set_hang_hook``) rather than called
    from this handler, because the request that notices a hang is usually not
    this one — the 1 Hz ``/nets/state`` sweep gets there first, and it
    deliberately swallows a single hub's failure so one bad hub cannot hide the
    rest. Detecting and responding in the same place covers every caller.

    A hub's lock key IS its VISA address whenever the net has one, which is
    what the sysfs gate needs; a driver falling back to a synthetic key just
    fails that gate and no restart happens. Scheduled rather than run inline so
    the in-flight request can still answer 504 — see
    ``self_restart.schedule_self_restart_for_hang``. Same sysfs gate and
    cooldown stamp as the unreachable path, so a hub that is genuinely
    unplugged still does not send the service into a restart loop."""
    _self_restart.schedule_self_restart_for_hang(
        lock_key, f"usb hub operation on {lock_key}",
        service="box_http_server", stamp_path=_BHS_SELF_RESTART_STAMP)


# Serialize hub calls within this process. The Acroname/YKUSH drivers also
# hold a cross-process flock per physical hub (see automation/usb_hub), and
# bounding the wait here keeps concurrent HTTP requests from queueing on it.
#
# The bound is the point. This lock used to be taken with a plain `with`, so a
# single hub call stuck in native code held it forever and every later request
# — including the 1 Hz state polls — blocked behind it with no timeout, which
# is how one wedged hub took the whole USB endpoint down. The wait has to
# resolve well inside the callers' own HTTP timeouts, or they report a
# transport timeout instead of the real error.
#
# Matched to the drivers' hub lock (usb_net._LOCK_TIMEOUT_S), which this one
# sits in front of. A request that waits here and then waits again inside the
# driver can spend up to the sum before answering; that needs both a wedged
# hub AND a second caller already queued, and both waits end in the same 503,
# so the loser of that race loses only the message, never correctness.
_USB_LOCK_TIMEOUT_S = 10.0

_usb_lock = threading.Lock()

# Serialize dfu-util runs separately from hub-port ops: a DFU download can
# take minutes and must not block enable/disable/state calls.
_dfu_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# sysfs USB bus enumeration (GET /usb/devices)
# --------------------------------------------------------------------------- #

# The implementation moved to lager.util.usb_sysfs so the USB hub drivers can
# use it too: a driver cannot import this module (it would be a cycle), but both
# layers can import util. Re-exported here because /usb/devices and its tests
# have always imported it from this module.
from lager.util.usb_sysfs import enumerate_usb_devices  # noqa: F401

# Kept in this module, not imported, so tests can patch the route's sysfs root
# by patching this attribute. The route passes it explicitly for that reason.
_SYSFS_USB_ROOT = "/sys/bus/usb/devices"


# --------------------------------------------------------------------------- #
# dfu-util (POST /usb/dfu)
# --------------------------------------------------------------------------- #

_DFU_ACTIONS = ("list", "download", "detach")
_DFU_DEFAULT_TIMEOUT_S = 120
_DFU_MAX_TIMEOUT_S = 600
# Soft cap on decoded firmware size. Flask's request body limit is 100MB;
# DFU images are typically far smaller, and a 100MB base64 body would
# pin the DFU lock and /tmp for the whole download window.
_DFU_MAX_FIRMWARE_BYTES = 32 * 1024 * 1024
_DFU_SAFE_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
# Per-stream cap on the output quoted in a failure's `error` message. A full
# dfu-util run is a few dozen lines, so this normally quotes all of it; the
# uncapped streams are always in `value`.
_DFU_ERROR_STREAM_CHARS = 4096

# `dfu-util -l` device lines, e.g.:
# Found DFU: [0483:df11] ver=2200, devnum=42, cfg=1, intf=0, path="1-1.4",
#   alt=1, name="@Option Bytes ...", serial="STM32..."
_DFU_LIST_RE = re.compile(
    r'^Found (?P<mode>DFU|Runtime): \[(?P<vid>[0-9a-fA-F]{4}):'
    r'(?P<pid>[0-9a-fA-F]{4})\] (?P<rest>.*)$'
)
_DFU_KV_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^,]*))')


def _parse_dfu_list(stdout):
    """Parse ``dfu-util -l`` output into structured device entries."""
    devices = []
    for line in stdout.splitlines():
        match = _DFU_LIST_RE.match(line.strip())
        if not match:
            continue
        entry = {
            "mode": match.group("mode"),
            "vid": match.group("vid").lower(),
            "pid": match.group("pid").lower(),
        }
        for key, quoted, bare in _DFU_KV_RE.findall(match.group("rest")):
            value = quoted if quoted else bare.strip()
            if key in ("devnum", "cfg", "intf", "alt"):
                try:
                    entry[key] = int(value)
                    continue
                except ValueError:
                    pass
            entry[key] = value
        devices.append(entry)
    return devices


def _build_dfu_args(action, params, firmware_path=None):
    """Build the dfu-util argv for one action. Pure — unit-testable."""
    args = ["dfu-util"]
    vid_pid = params.get("vid_pid")
    if vid_pid:
        args += ["-d", str(vid_pid)]
    serial = params.get("serial")
    if serial:
        args += ["-S", str(serial)]
    if action == "list":
        args += ["-l"]
        return args
    alt = params.get("alt")
    if alt is not None:
        args += ["-a", str(alt)]
    if action == "detach":
        args += ["-e"]
        return args
    # download
    dfuse_address = params.get("dfuse_address")
    if dfuse_address:
        args += ["-s", str(dfuse_address)]
    args += ["-D", firmware_path]
    if params.get("reset"):
        args += ["-R"]
    return args


def _dfu_timeout(params):
    try:
        timeout = float(params.get("timeout_seconds") or _DFU_DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = _DFU_DEFAULT_TIMEOUT_S
    return max(1.0, min(timeout, _DFU_MAX_TIMEOUT_S))


def _dfu_stream_excerpt(text, limit=_DFU_ERROR_STREAM_CHARS):
    """The end of one captured stream, at most *limit* characters.

    A progress bar redraws itself with carriage returns, so each line keeps
    only its last redraw. The cut falls on a line boundary and is marked with
    the number of lines left out.
    """
    # split('\n'), not splitlines(): splitlines() also splits on '\r' and
    # would keep every redraw as a line of its own.
    lines = [line.rstrip('\r').rsplit('\r', 1)[-1].rstrip()
             for line in text.split('\n')]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    kept, size = [], 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > limit:
            if not kept:
                # One line longer than the whole cap: keep its end.
                kept.append(line[-limit:])
            break
        kept.append(line)
    kept.reverse()
    dropped = len(lines) - len(kept)
    if dropped:
        kept.insert(0, f'[... {dropped} earlier lines]')
    return '\n'.join(kept)


def _dfu_failure_message(exit_code, stdout, stderr):
    """The `error` message for a dfu-util run that exited non-zero.

    Both streams are quoted, each under its own label and cap, and no line
    is filtered out. dfu-util reports a device failure (``DFU state(10) =
    dfuERROR, ...``) on stdout for a raw download and on stderr for DfuSe,
    and always warns about a missing DFU suffix on stderr, so neither stream
    can stand in for the other. The suffix warnings stay in: a dfu-util
    release that requires the suffix makes them the failure itself.
    """
    sections = []
    for label, text in (('stderr', stderr), ('stdout', stdout)):
        excerpt = _dfu_stream_excerpt(text or '')
        if excerpt:
            sections.append(f'{label}:\n{excerpt}')
    if not sections:
        return f'dfu-util exited with code {exit_code}: no output'
    return '\n'.join([f'dfu-util exited with code {exit_code}'] + sections)


def _run_dfu_util(args, timeout):
    """Run dfu-util, returning (exit_code, stdout, stderr)."""
    proc = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def register_usb_routes(app: Flask) -> None:
    """Register USB HTTP routes with the Flask app."""

    # This process runs under start-services.sh's supervisor, so it is one of
    # the few that may answer a hung hub by exiting. Claiming that here, next
    # to the cooldown stamp it uses, keeps the whole self-restart policy for
    # box_http_server in one file.
    usb_net.set_hang_hook(_self_restart_on_hung_hub)

    @app.route('/usb/command', methods=['POST'])
    def usb_command_http():
        """
        Execute a USB hub command against a configured USB net.

        Request body:
        {
            "netname": "usb1",
            "action": "enable" | "disable" | "toggle" | "state"
                    | "cycle" | "recover",
            "off_time": 1.0        # optional, `cycle` only
        }

        Returns:
        {
            "success": true,
            "action": "toggle",
            "state": "enabled" | "disabled",   # resulting port state
            "message": "USB port 'usb1' toggled → disabled"
        }
        """
        try:
            data, error = json_object_body()
            if error is not None:
                return jsonify({'success': False, 'error': error}), 400
            netname = data.get('netname')
            action = data.get('action')

            if not netname or action not in _VALID_ACTIONS:
                return jsonify({
                    'success': False,
                    'error': ('netname and action (' + '|'.join(_VALID_ACTIONS)
                              + ') are required'),
                }), 400

            refused = policy_gate.refusal(netname, _USB_POLICY_ACTIONS[action])
            if refused is not None:
                return refused

            # Validated in the driver layer (usb_net.validate_off_time), so the
            # range and its reasoning live in one place; here we only forward it
            # when the action actually takes one.
            call_args = ()
            if action in _ACTIONS_WITH_OFF_TIME and data.get('off_time') is not None:
                call_args = (data.get('off_time'),)

            # Bounded acquire, not `with`: a hub call wedged in native code
            # holds this lock for the life of the process, and queueing behind
            # it forever is the failure this endpoint is being protected from.
            if not _usb_lock.acquire(timeout=_USB_LOCK_TIMEOUT_S):
                logger.warning(
                    "[HTTP] /usb/command %s %s: hub lock still held after %.0fs",
                    action, netname, _USB_LOCK_TIMEOUT_S)
                return jsonify({
                    'success': False,
                    'error': 'hub-busy: another USB hub operation is still running',
                }), 503

            try:
                result = getattr(usb_hub, action)(netname, *call_args)
            # HubOperationTimeout is a USBBackendError; it must be matched
            # first or a hang reports as an ordinary backend error (502).
            except HubOperationTimeout as e:
                # The self-restart was already scheduled by the driver layer's
                # hang hook (see _self_restart_on_hung_hub); this request's job
                # is just to say what happened before the respawn lands.
                logger.error("[HTTP] /usb/command %s %s hung: %s",
                             action, netname, e)
                return jsonify({
                    'success': False, 'error': f'hub-op-timeout: {e}',
                }), 504
            except DeviceLockError as e:
                # Neither lock layer could claim the hub in time — another
                # thread or another box process still has it.
                logger.warning("[HTTP] /usb/command hub unavailable: %s", e)
                return jsonify({'success': False, 'error': f'hub-busy: {e}'}), 503
            except LibraryMissingError as e:
                logger.warning("[HTTP] /usb/command library missing: %s", e)
                return jsonify({'success': False, 'error': f'library-missing: {e}'}), 500
            except DeviceNotFoundError as e:
                logger.warning("[HTTP] /usb/command device not found: %s", e)
                # "device not found" + still in sysfs = wedged USB context.
                restarting = _self_restart_if_wedged(netname, action, e)
                if restarting:
                    body = {'success': False, 'error': restarting_message(e)}
                else:
                    body = {'success': False, 'error': f'device-not-found: {e}'}
                # Same optional fields as /nets/state, same rule: the error
                # string above is complete on its own and these only let a
                # client present it better. Absent when the driver did not
                # classify, so an older CLI sees exactly what it saw before.
                # Kept on the restarting answer too: why the hub would not
                # open is still the diagnosis if the respawn does not fix it.
                if getattr(e, 'classification', None):
                    body['reason_code'] = e.classification
                if getattr(e, 'detail', None):
                    body['reason_detail'] = e.detail
                return jsonify(body), (503 if restarting else 404)
            except PortStateError as e:
                logger.warning("[HTTP] /usb/command port-state error: %s", e)
                return jsonify({'success': False, 'error': f'port-state: {e}'}), 409
            except USBBackendError as e:
                logger.exception("[HTTP] /usb/command backend error")
                return jsonify({'success': False, 'error': f'backend: {e}',
                                'fault': fault_body(netname, 'usb', True)}), 502
            except KeyError as e:
                # Net not found in saved_nets.json (raised by dispatcher).
                logger.warning("[HTTP] /usb/command unknown net: %s", e)
                return jsonify({'success': False, 'error': f"USB net not found: {e}"}), 404
            except (RuntimeError, FileNotFoundError) as e:
                logger.exception("[HTTP] /usb/command dispatcher error")
                return jsonify({'success': False, 'error': str(e)}), 502
            finally:
                _usb_lock.release()

            # toggle and state both return the live port state from the
            # dispatcher; enable/disable are unambiguous from the action itself.
            reconnected = None
            # For a recover, the ports re-powered, when the driver says.
            ports = None
            # For a cycle, which of the four results it was, as a field a
            # caller can test instead of the message text.
            outcome = None
            if action == "toggle":
                state = "enabled" if result else "disabled"
                message = f"USB port '{netname}' toggled → {state}"
            elif action == "state":
                state = "enabled" if result else "disabled"
                message = f"USB port '{netname}' is {state}"
            elif action == "cycle":
                # A cycle always ends powered, so the port state is not in
                # question; what the caller wants to know is whether the device
                # came back.
                #
                # `None` carries two different facts and they need different
                # words. During a hardware fault a false "no device here" is
                # close to the most expensive thing a tool can say, because it
                # points the investigation at the device rather than at the
                # tool -- which is exactly what it cost on #417. So the empty
                # case is only claimed when the bus can actually be read.
                state = "enabled"
                reconnected = result
                if result is True:
                    outcome = "reconnected"
                    message = (f"USB port '{netname}' power-cycled; "
                               "device re-enumerated")
                elif result is False:
                    outcome = "not_reconnected"
                    message = (f"USB port '{netname}' power-cycled, but the "
                               "device did not come back before the timeout")
                elif enumerate_usb_devices():
                    outcome = "no_device"
                    # Said as what was seen at the start, not as a fact
                    # about the port: a device still coming up after a recent
                    # power-on is in neither sample (#730).
                    message = (f"USB port '{netname}' power-cycled; nothing on "
                               "this port was on the USB bus when the cycle "
                               "started, so re-enumeration was not confirmed")
                else:
                    outcome = "topology_unreadable"
                    message = (f"USB port '{netname}' power-cycled "
                               "(re-enumeration not verified: the box's USB "
                               "topology could not be read)")
            elif action == "recover":
                state = "enabled"
                ports = list(result) if result else None
                message = (f"USB port '{netname}': power restored"
                           + (" on port(s) " + ", ".join(str(p) for p in ports)
                              if ports else ""))
            elif action == "disable":
                state = "disabled"
                message = f"USB port '{netname}' disabled"
                if result:
                    # The single most misread behaviour of USB power switching,
                    # said where someone is about to go and check lsusb.
                    message += (" — the device stays listed in lsusb, and keeps "
                                "its /dev nodes, until power returns; the kernel "
                                "cannot see the disconnect while the port is off")
            else:
                state = "enabled" if action == "enable" else "disabled"
                message = f"USB port '{netname}' {action}d"

            body = {
                'success': True,
                'action': action,
                'state': state,
                'message': message,
            }
            if reconnected is not None:
                body['reconnected'] = reconnected
            if outcome is not None:
                body['outcome'] = outcome
            if ports is not None:
                body['ports'] = ports
            return jsonify(body)
        except Exception as e:
            logger.exception("[HTTP] /usb/command unexpected error")
            # YKUSH/pykush raises a plain "device not found" (not lager's
            # DeviceNotFoundError), so an unreachable wedge lands here. Only
            # self-restart when the error means the device is unreachable (not
            # a device that responded with an error).
            if (_self_restart.looks_like_device_unreachable(e)
                    and _self_restart_if_wedged(
                        locals().get('netname'), locals().get('action'), e)):
                return jsonify({
                    'success': False,
                    'error': restarting_message(e),
                }), 503
            return jsonify({'success': False, 'error': str(e)}), 500

    @app.route('/usb/devices', methods=['GET'])
    def usb_devices_http():
        """
        Enumerate USB devices on the box's bus from sysfs.

        Optional query parameters: vid, pid (hex, with or without 0x),
        serial (exact iSerial match).

        Returns:
        {
            "success": true,
            "devices": [
                {"sysfs_name": "1-1.4", "vid": "0483", "pid": "df11",
                 "serial": "...", "product": "...", "manufacturer": "...",
                 "busnum": "1", "devnum": "42", "devpath": "1.4",
                 "device_class": "00", "speed": "12"},
                ...
            ]
        }
        """
        try:
            devices = enumerate_usb_devices(
                # Passed explicitly rather than defaulted inside the helper so
                # this module's _SYSFS_USB_ROOT stays the thing tests patch.
                sysfs_root=_SYSFS_USB_ROOT,
                vid=request.args.get('vid'),
                pid=request.args.get('pid'),
                serial=request.args.get('serial'),
            )
            return jsonify({'success': True, 'devices': devices})
        except Exception as e:
            logger.exception("[HTTP] /usb/devices unexpected error")
            return jsonify({'success': False, 'error': str(e)}), 500

    @app.route('/usb/dfu', methods=['POST'])
    def usb_dfu_http():
        """
        Run dfu-util on the box.

        Request body (the box-level {action, params} envelope):
        {
            "action": "list" | "download" | "detach",
            "params": {
                "vid_pid": "0483:df11",         # optional -d filter
                "serial": "STM32...",           # optional -S filter
                "alt": 0,                       # optional -a (download/detach)
                "dfuse_address": "0x08000000",  # optional -s (download, DfuSe)
                "reset": true,                  # optional -R (download)
                "firmware": "<base64>",         # required for download
                "filename": "fw.bin",           # optional, temp-file suffix
                "timeout_seconds": 120          # optional, clamped to 600
            }
        }

        Returns the command envelope; `value` carries `devices` for list,
        and `exit_code` / `stdout` / `stderr` for every action.

        A non-zero dfu-util exit is HTTP 502 with the full streams still in
        `value`. Its `error` names the exit code and quotes the end of
        stderr and of stdout, each labelled and capped separately.
        """
        firmware_path = None
        try:
            data, error = json_object_body()
            if error is None:
                params, error = params_object(data)
            if error is not None:
                return jsonify({'success': False, 'error': error}), 400
            action = data.get('action')
            if action not in _DFU_ACTIONS:
                return jsonify({
                    'success': False,
                    'error': 'action (list|download|detach) is required',
                }), 400

            if action != 'list':
                # DFU addresses a USB device, not a saved net, so an envelope
                # allows it under the reserved name `dfu`.
                refused = policy_gate.refusal(policy_gate.RESERVED_DFU, 'flash')
                if refused is not None:
                    return refused

            dfu_util = shutil.which('dfu-util')
            if dfu_util is None:
                return jsonify({
                    'success': False,
                    'error': ('dfu-util-missing: dfu-util is not installed on '
                              'this box. Install it with '
                              "'lager box-config apt add dfu-util'"),
                }), 500

            if action == 'download':
                firmware_b64 = params.get('firmware')
                if not firmware_b64:
                    return jsonify({
                        'success': False,
                        'error': "download requires base64 'firmware' in params",
                    }), 400
                if not isinstance(firmware_b64, str):
                    return jsonify({
                        'success': False,
                        'error': "'firmware' must be a base64 string",
                    }), 400
                filename = params.get('filename')
                if filename is not None and not isinstance(filename, str):
                    return jsonify({
                        'success': False,
                        'error': "'filename' must be a string",
                    }), 400
                try:
                    firmware = base64.b64decode(firmware_b64, validate=True)
                except (binascii.Error, ValueError) as e:
                    return jsonify({
                        'success': False,
                        'error': f'invalid base64 firmware: {e}',
                    }), 400
                if len(firmware) > _DFU_MAX_FIRMWARE_BYTES:
                    return jsonify({
                        'success': False,
                        'error': (f'firmware exceeds '
                                  f'{_DFU_MAX_FIRMWARE_BYTES} byte limit'),
                    }), 400
                suffix = os.path.splitext(filename or '')[1] or '.bin'
                if not _DFU_SAFE_SUFFIX_RE.match(suffix):
                    suffix = '.bin'
                fd, firmware_path = tempfile.mkstemp(
                    prefix='lager-dfu-', suffix=suffix)
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(firmware)

            args = _build_dfu_args(action, params, firmware_path)
            # Use the resolved binary path so PATH cannot change between
            # the which() check and the subprocess.
            args[0] = dfu_util
            timeout = _dfu_timeout(params)
            try:
                with _dfu_lock:
                    exit_code, stdout, stderr = _run_dfu_util(args, timeout)
            except subprocess.TimeoutExpired:
                return jsonify({
                    'success': False,
                    'error': f'dfu-util timed out after {timeout:.0f}s',
                }), 504

            value = {'exit_code': exit_code, 'stdout': stdout, 'stderr': stderr}
            if exit_code != 0:
                return jsonify({
                    'success': False,
                    'action': action,
                    'value': value,
                    'error': _dfu_failure_message(exit_code, stdout, stderr),
                }), 502

            if action == 'list':
                value['devices'] = _parse_dfu_list(stdout)
                message = f"Found {len(value['devices'])} DFU device(s)"
            else:
                message = f'dfu-util {action} completed'
            return jsonify({
                'success': True,
                'action': action,
                'value': value,
                'message': message,
            })
        except Exception as e:
            logger.exception("[HTTP] /usb/dfu unexpected error")
            return jsonify({'success': False, 'error': str(e)}), 500
        finally:
            if firmware_path:
                try:
                    # Contained at the sink, against the directory mkstemp
                    # actually used. See lager.util.paths for why the check
                    # sits here rather than where the file was created.
                    _staging = tempfile.gettempdir()
                    _rm = os.path.normpath(firmware_path)
                    if not _rm.startswith(_staging + os.sep):
                        raise ValueError('refusing to remove outside staging')
                    os.remove(_rm)
                except OSError:
                    pass
