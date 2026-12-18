#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Lager Debug Service - Persistent Box Service

This service runs continuously on the box, eliminating:
- Python interpreter startup overhead (~400ms)
- Module import overhead (~800ms)
- Script upload overhead (~200ms)

Total savings: ~1.4s per command

The service exposes a simple HTTP API for debug commands.
"""
import sys
import json
import logging
import signal
import time
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from typing import Dict, Any

# Import all debug functions at startup (once!)
from lager import policy, safety
from lager.debug import (
    connect_jlink,
    disconnect,
    flash_device,
    chip_erase,
    get_jlink_status,
)
from lager.debug.gdb import get_controller, get_arch, reset as gdb_reset
from lager.debug.api import (
    JLinkNotRunning,
    clear_script_file,
    jlink_erase_plan,
    purge_legacy_script_file,
    _erase_failure,
)
from lager.debug.target_probe import target_attached
from lager.debug.probe_lock import ProbeBusyError, probe_lock
from lager.debug import failure as debug_failure
from lager.util import dut_images as image_record
from lager.debug.erase_bounds import bounds_dict, validate_bounds
from lager.debug.jlink import JLink
from lager.debug.openocd_flash import resolve_erase_range as openocd_erase_range
from lager.debug.gdbserver import (
    start_jlink_gdbserver,
    stop_jlink_gdbserver,
    get_jlink_gdbserver_status,
)
from lager.debug.probes import (
    BINDABLE_SERIAL_RE,
    resolve_serial_from_net,
    resolve_backend,
    parse_jlink_serial,
    parse_probe_serial,
    parse_device_field,
    compute_slot,
    gdb_port_for_slot,
    swo_port_for_slot,
    telnet_port_for_slot,
    rtt_port_for_slot,
    openocd_telnet_port_for_slot,
    openocd_tcl_port_for_slot,
    jlink_gdbserver_pidfile,
    openocd_pidfile,
    is_da1469x,
    BACKEND_JLINK,
    BACKEND_OPENOCD,
)
from lager.debug.openocd import (
    start_openocd_gdbserver,
    stop_openocd,
    get_openocd_status,
    OpenOcdRpc,
    OpenOcdRpcError,
)
from lager.debug.openocd_flash import (
    ERASE_RPC_TIMEOUT_S,
    FLASH_ERRORS,
    FLASH_RPC_TIMEOUT_S,
    erase_target,
    flash_target,
)

OPENOCD_CONFIG_TEMP_PATH = '/tmp/lager_openocd_user.cfg'


def _resolve_device_type(net: Dict[str, Any]) -> str:
    """Extract device type from net config. Raises ValueError if unresolvable.

    The returned string may still carry an ``@<channel>`` suffix used to pick
    an FTDI interface; the OpenOCD backend strips it via
    :func:`lager.debug.probes.parse_device_field` before doing target.cfg
    lookup. The J-Link backend ignores it (J-Link probes are single-channel).
    """
    device = net.get('channel') or net.get('pin')
    if not device or device == 'unknown':
        raise ValueError(
            f"Cannot determine device type from net '{net.get('name', '?')}'. "
            f"Check net configuration (expected 'channel' or 'pin' field)."
        )
    return device


def _resolve_probe_channel(net: Dict[str, Any]):
    """Pick the FTDI interface channel (0..3) for *net*, or None.

    Net-level ``probe_channel`` wins; otherwise we parse it out of the
    ``@<channel>`` suffix on the device field. Non-int values are ignored.
    """
    raw = net.get('probe_channel')
    if raw is not None:
        try:
            ch = int(raw)
            if 0 <= ch <= 3:
                return ch
        except (TypeError, ValueError):
            pass
    device = net.get('channel') or net.get('pin')
    _target, parsed = parse_device_field(device)
    return parsed


# Endpoints that drive the probe, and the operation name each holds the probe
# lock under. The lock covers the WHOLE handler, not just the J-Link calls in
# it: /debug/connect checks status, stops the running server on a force
# reconnect and starts a new one, and a flash running between those steps had
# its GDB server stopped under it. Re-entrant, so the api.py functions these
# handlers call take it again without waiting. /debug/rtt is not here: it
# streams for as long as the client reads, and would hold the probe for that
# long.
_PROBE_LOCKED_ENDPOINTS = {
    '/debug/connect': 'connect',
    '/debug/disconnect': 'disconnect',
    '/debug/reset': 'reset',
    '/debug/halt': 'halt',
    '/debug/flash': 'flash',
    '/debug/erase': 'erase',
    '/debug/memrd': 'memrd',
    # Short: one scan of target RAM for the RTT control block. Locked so it
    # never reads RAM through the probe while a flash or reset holds it.
    '/debug/rtt/probe': 'rtt_probe',
}


def _rtt_console_name(data):
    """The console-capture name (``NET:rttN``) a /debug/rtt request reads, or None."""
    net = data.get('net') if isinstance(data, dict) else None
    name = net.get('name') if isinstance(net, dict) else None
    channel = data.get('channel', 0) if isinstance(data, dict) else 0
    if not isinstance(name, str) or not name or not isinstance(channel, int):
        return None
    return f'{name}:rtt{channel}'


def _rtt_up_channel_listed(listing, channel):
    """Whether OpenOCD's ``rtt channels`` output lists up-channel *channel*.

    The listing has an ``Up-channels:`` section of ``<n>: <name> <size> <flags>``
    lines; with no control block found, the command fails and *listing* is ''.
    """
    import re
    if not listing or 'Up-channels' not in listing:
        return False
    up = listing.split('Up-channels', 1)[1].split('Down-channels', 1)[0]
    return re.search(rf'^\s*{int(channel)}:', up, re.MULTILINE) is not None


def _lock_serial(data):
    """The probe-lock key for a request's net.

    Its probe serial, the key the api.py functions the handler calls lock on.
    With no serial:
    - An OpenOCD net keys on its address (`da14695@A`), so two such probes on
      one box do not wait for each other. Nothing below the handler takes a
      J-Link lock for it.
    - A J-Link net stays on the shared `default` key. J-Link then opens
      whichever probe it finds first, so two such nets can land on the same
      one.
    """
    net = data.get('net') if isinstance(data, dict) else None
    if not isinstance(net, dict):
        return None
    try:
        serial = resolve_serial_from_net(net)
        if serial:
            return serial
        if resolve_backend(net) == BACKEND_OPENOCD and net.get('address'):
            return f'openocd-{net["address"]}'
    except Exception:  # noqa: BLE001 -- the handler reports a bad net itself
        pass
    return None


def _resolve_probe(net: Dict[str, Any]):
    """Return (serial, slot, gdb_port, swo_port, telnet_port, rtt_port) for *net*.

    The slot is computed deterministically from the sorted list of *all*
    debug-probe serials currently in saved_nets.json (J-Link **and** OpenOCD
    probes share the slot pool, so their port windows never collide). Each
    probe gets a distinct three-port GDB-side window:

    * GDB protocol:  ``2331 + 3*slot`` (consumed by either backend)
    * SWO output:    ``2332 + 3*slot`` (J-Link only)
    * Telnet I/O:    ``2333 + 3*slot`` (J-Link only)
    * RTT base:      ``9090 + 2*slot`` (either backend)

    Probes without a parseable serial — and any failure to read the cache —
    fall back to slot 0 / legacy ports for backwards compatibility.
    """
    serial = resolve_serial_from_net(net) if isinstance(net, dict) else None
    slot = 0
    if serial:
        try:
            from lager.cache import get_nets_cache
            all_serials = []
            for n in get_nets_cache().get_nets():
                if n.get('role') != 'debug':
                    continue
                # parse_probe_serial accepts any recognised debug probe VID,
                # so OpenOCD probes participate in the same slot pool.
                s = parse_probe_serial(n.get('address'))
                if s:
                    all_serials.append(s)
            slot = compute_slot(serial, all_serials)
        # Defensive: a slot-allocator failure must never block a debug session,
        # so swallow anything (broken cache file, missing module, surprise type).
        # The fallback to slot 0 / legacy ports keeps single-probe boxes working.
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f'Slot allocation failed for serial {serial!r}; falling back to slot 0: {exc}'
            )
            slot = 0
    return (
        serial,
        slot,
        gdb_port_for_slot(slot),
        swo_port_for_slot(slot),
        telnet_port_for_slot(slot),
        rtt_port_for_slot(slot),
    )


def _openocd_ports_for_slot(slot):
    """OpenOCD-only port pair (telnet, tcl) for *slot*."""
    return (openocd_telnet_port_for_slot(slot), openocd_tcl_port_for_slot(slot))


def _gdbserver_running_for_net(net, serial):
    """Backend-aware version of ``get_jlink_gdbserver_status``.

    Returns ``(running, pid, backend)`` so handlers don't have to duplicate
    the dispatch logic.
    """
    backend = resolve_backend(net)
    if backend == BACKEND_OPENOCD:
        st = get_openocd_status(serial=serial)
        return (st['running'], st.get('pid'), backend)
    st = get_jlink_gdbserver_status(serial=serial)
    return (st['running'], st.get('pid'), backend)


def _clear_stale_pidfile(backend, serial):
    """Remove this probe's pidfile when no live server is behind it.

    ``start_jlink_gdbserver`` unlinks the pidfile on one of its failure arms
    but not the other, so a failed connect could leave a file naming a PID
    that never started -- and every later status check believed it. Only
    unlink when nothing is actually listening, so this can never delete a
    healthy server's pidfile.
    """
    import os

    if backend == BACKEND_OPENOCD:
        pidfile = openocd_pidfile(serial)
        running = get_openocd_status(serial=serial).get('running')
    else:
        pidfile = jlink_gdbserver_pidfile(serial)
        running = get_jlink_gdbserver_status(serial=serial).get('running')

    if running:
        return

    try:
        os.unlink(pidfile)
        logger.info('Removed stale pidfile %s after a failed connect', pidfile)
    except FileNotFoundError:
        pass


class BadDebugRequest(ValueError):
    """A request this service will not act on because it is malformed.

    Separated from the generic failure path so the handler can answer 400
    rather than 500: the caller sent something unusable, which is not the same
    as the box being unable to do the work. ``cli/core/net_helpers.py`` keys
    its "update the box" hint on the shape of a failure, so the status has to
    be honest about which of the two happened.
    """


def _port_or_reject(data, key, default):
    """Return ``data[key]`` as a TCP port, or raise ValueError.

    These are overrides a client may send on /debug/connect, and they are used
    to build the debug backend's command line -- OpenOCD ``-c`` arguments and
    JLinkGDBServer's ``-port``/``-swoport`` family. A port is an integer; a
    request carrying anything else is malformed rather than a port we should
    try to honour, so this rejects instead of coercing quietly.
    """
    # Absent means "no override" and yields the slot allocator's value, which
    # is what this used to do. Present means it gets checked -- including an
    # explicit null, which would otherwise flow on and fail later in arithmetic
    # rather than here where we can name the field.
    if key not in data:
        return default
    raw = data[key]
    # bool is an int subclass, so ``true`` would otherwise arrive as port 1.
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise BadDebugRequest(f'{key} must be an integer, got {raw!r}')
    try:
        port = int(raw)
    except ValueError:
        raise BadDebugRequest(f'{key} must be an integer, got {raw!r}')
    if not 1 <= port <= 65535:
        raise BadDebugRequest(f'{key} must be between 1 and 65535, got {port}')
    return port


def _serial_or_reject(serial):
    """Return *serial* unchanged, or raise if no backend could bind to it.

    Both backends apply ``probes.BINDABLE_SERIAL_RE`` before building their
    command line. Checking it here too means a malformed request is answered
    at the boundary, before anything is stopped or started, instead of
    surfacing later as a failure of the connect itself.
    """
    if serial and not BINDABLE_SERIAL_RE.fullmatch(serial):
        raise BadDebugRequest(
            f'probe serial is not one any backend can bind to: {serial!r}. '
            f'Expected only letters, digits, dot, underscore or hyphen.'
        )
    return serial


# Transports /debug/connect starts a backend with. JLinkGDBServer takes the
# name as ``-if``; OpenOCD turns it into ``transport select`` (``hla_swd`` /
# ``hla_jtag`` on an ST-Link).
CONNECT_TRANSPORTS = ('SWD', 'JTAG')


def _transport_or_reject(data):
    """Return the requested debug transport, upper-cased, or raise.

    Absent means SWD, which is what /debug/connect always used before it read
    the field. Anything outside CONNECT_TRANSPORTS is refused here, before
    anything is stopped or started.
    """
    raw = data.get('transport')
    if raw is None:
        return 'SWD'
    if isinstance(raw, str) and raw.strip().upper() in CONNECT_TRANSPORTS:
        return raw.strip().upper()
    raise BadDebugRequest(
        f'transport must be one of {", ".join(CONNECT_TRANSPORTS)}, got {raw!r}')


def _get_openocd_config_file(net=None):
    """Resolve a user OpenOCD ``.cfg`` for *net*, write to disk, return path.

    Mirrors ``_get_script_file`` but for the OpenOCD backend. Priority order:

    1. ``net['openocd_config']`` from the POST body (base64-encoded content).
    2. ``openocd_config`` on the saved net via NetsCache.
    3. An existing temp file from a previous connect.

    None means "no user config, rely on built-in interface/target configs".
    """
    import os
    import base64
    from lager.cache import get_nets_cache

    def _write_b64(b64: str, source: str) -> str:
        try:
            with open(OPENOCD_CONFIG_TEMP_PATH, 'wb') as f:
                f.write(base64.b64decode(b64))
            logger.info(f'Wrote OpenOCD config to {OPENOCD_CONFIG_TEMP_PATH} ({source})')
            return OPENOCD_CONFIG_TEMP_PATH
        except Exception as e:
            logger.warning(f'Failed to write OpenOCD config from {source}: {e}')
            return None

    if isinstance(net, dict):
        emb = net.get('openocd_config')
        if isinstance(emb, str) and emb.strip():
            path = _write_b64(emb, 'POST net body')
            if path:
                return path
        name = net.get('name')
        if name:
            try:
                saved = get_nets_cache().find_by_name(name)
                if saved and saved.get('openocd_config'):
                    path = _write_b64(saved['openocd_config'], f'NetsCache:{name}')
                    if path:
                        return path
            except Exception as e:
                logger.warning(f'Failed to reconstruct openocd_config from NetsCache: {e}')

    if os.path.exists(OPENOCD_CONFIG_TEMP_PATH):
        return OPENOCD_CONFIG_TEMP_PATH
    return None


def _get_script_file(net=None):
    """Write J-Link script to temp path and return it, or None.

    When *net* is a dict, prefer (in order): embedded ``jlink_script`` from the
    request body, then NetsCache by ``net['name']``. Only then fall back to an
    existing temp file from a previous connect — this avoids stale scripts and
    fixes erase/flash when the POST body carries the script but NetsCache lags.

    When *net* is a str, treat it as a net name (legacy callers).

    When *net* is None, only return the temp path if it already exists.
    """
    import os
    import base64
    from lager.cache import get_nets_cache

    from lager.debug import probes as _probes
    from lager.debug.api import _net_slug, SCRIPT_NAME_TEMPLATE

    net_name = net.get('name') if isinstance(net, dict) else (
        net if isinstance(net, str) else None)

    # Joined inline rather than through ``api.script_path_for_net``: a
    # containment check is only credited to the function that performs the
    # join. See lager.util.paths. The slug is the real defence.
    _slug = _net_slug(net_name)
    target_path = None
    if _slug:
        target_path = os.path.normpath(os.path.join(
            _probes.RUNTIME_DIR, SCRIPT_NAME_TEMPLATE.format(_slug)))
        if not target_path.startswith(_probes.RUNTIME_DIR + os.sep):
            raise ValueError(
                f'refusing a path outside {_probes.RUNTIME_DIR!r}')

    def _write_b64_script(b64: str, source: str):
        if not target_path:
            # No net, no owner, nowhere safe to put it. Writing to a shared path
            # is what let one net's script run under another's operations.
            logger.warning('Refusing to write a J-Link script with no net (%s)', source)
            return None
        # Rebuilt here rather than taken from the closure: the check above
        # belongs to the enclosing function, and this is where the file opens.
        _wpath = os.path.normpath(os.path.join(
            _probes.RUNTIME_DIR, SCRIPT_NAME_TEMPLATE.format(_net_slug(net_name))))
        if not _wpath.startswith(_probes.RUNTIME_DIR + os.sep):
            raise ValueError(
                f'refusing a path outside {_probes.RUNTIME_DIR!r}')
        with open(_wpath, 'wb') as f:
            f.write(base64.b64decode(b64))
        logger.info(f'Wrote J-Link script for net {net_name} to {target_path} ({source})')
        return target_path

    if isinstance(net, dict):
        emb = net.get('jlink_script')
        if isinstance(emb, str) and emb.strip():
            try:
                return _write_b64_script(emb, 'POST net body')
            except Exception as e:
                logger.warning(f'Failed to write embedded jlink_script: {e}')
        name = net.get('name')
        if name:
            try:
                saved = get_nets_cache().find_by_name(name)
                if saved and saved.get('jlink_script'):
                    return _write_b64_script(saved['jlink_script'], f'NetsCache:{name}')
            except Exception as e:
                logger.warning(f'Failed to reconstruct J-Link script from NetsCache: {e}')
    elif isinstance(net, str) and net.strip():
        try:
            saved = get_nets_cache().find_by_name(net)
            if saved and saved.get('jlink_script'):
                return _write_b64_script(saved['jlink_script'], f'NetsCache:{net}')
        except Exception as e:
            logger.warning(f'Failed to reconstruct J-Link script from NetsCache: {e}')

    # Fall back to THIS NET's own script only -- written by an earlier connect on
    # the same net -- never to "whatever script is on disk". That fallback is the
    # bug: `reset`/`erase`/`memrd`/`gdbserver` send no script, so they silently
    # inherited whichever net or test suite wrote last. See issue #195.
    # Rebuilt at the sink, like the writer above: the check further up belongs
    # to the branch that produced ``target_path``, and this is a separate use.
    if _slug:
        _rpath = os.path.normpath(os.path.join(
            _probes.RUNTIME_DIR, SCRIPT_NAME_TEMPLATE.format(_slug)))
        if not _rpath.startswith(_probes.RUNTIME_DIR + os.sep):
            raise ValueError(
                f'refusing a path outside {_probes.RUNTIME_DIR!r}')
        if os.path.exists(_rpath):
            logger.debug(f'Using {net_name} script file {_rpath}')
            return _rpath
    return None


# Configure logging
# Log to /tmp which is writable by all users in the container
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler('/tmp/lager-debug-service.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Service configuration
SERVICE_HOST = '0.0.0.0'  # Listen on all interfaces (container is isolated)
SERVICE_PORT = 8765
SERVICE_VERSION = '1.0.0'

# What this service can do beyond the original request shapes, listed on
# /health so a CLI can refuse a flag the box would silently ignore. A box
# that predates the list answers with no ``features`` key at all, which reads
# as "none". Append; never remove or rename an entry.
SERVICE_FEATURES = ('erase_range', 'halt', 'connect_transport',
                    'failure_reason', 'flash_verified', 'image_record')

# Track active connections (with thread safety for concurrent access)
active_connections = {}
connections_lock = threading.Lock()


def _parse_erase_range(data, device_type):
    """The ``erase_start`` / ``erase_size`` pair of a /debug/erase body, checked.

    Both absent (an older CLI, or no ``--erase-start``) is ``(None, None)``,
    the backend's default. Anything else must be a pair of ints the target
    can erase; ``ValueError`` names what is wrong, for a 400.
    """
    start = data.get('erase_start')
    size = data.get('erase_size')
    if start is None and size is None:
        return None, None
    if start is None or size is None:
        raise ValueError('erase_start and erase_size must be given together')
    validate_bounds(start, size, da1469x=is_da1469x(device_type))
    return start, size


def _erase_range_report(resolved):
    """The ``erase_range`` field of a /debug/erase response: a dict, or None for a full chip."""
    if resolved is None:
        return None
    start, length, source = resolved
    return bounds_dict(start, length, source)

# Service start time
start_time = None


def _record_flash(net, data, flashed_path, fmt, address, verified):
    """Record the image just programmed; the entry, or None if not recorded.

    The hash is of the bytes the box wrote, never a value the client sent.
    ``image_meta`` (file name, version, source-control state) is the
    client's own description.
    """
    try:
        name = net.get('name') if isinstance(net, dict) else None
        if not name:
            return None
        meta = data.get('image_meta')
        meta = meta if isinstance(meta, dict) else {}
        sha, size = image_record.sha256_file(flashed_path)
        return image_record.record_flash(
            name, sha256=sha, size=size,
            file_name=meta.get('fileName') or None, fmt=fmt,
            address=address if fmt == 'bin' else None,
            version=meta.get('version'), git=meta.get('git'),
            verified=verified, source=image_record.SOURCE_CLI,
            run_id=meta.get('runId'),
        )
    except Exception:  # pylint: disable=broad-except
        logger.exception('could not record the flashed image')
        return None


def _record_erase(net, *, full):
    try:
        name = net.get('name') if isinstance(net, dict) else None
        if not name:
            return None
        return image_record.record_erase(name, full=full,
                                         source=image_record.SOURCE_CLI)
    except Exception:  # pylint: disable=broad-except
        logger.exception('could not record the erase')
        return None


class DebugServiceHandler(BaseHTTPRequestHandler):
    """HTTP request handler for debug service."""

    def log_message(self, format, *args):
        """Override to use our logger."""
        logger.info(format % args)

    def refused_by_policy(self, net: Any, action: str) -> bool:
        """Answer 403 and return True when the bench policy refuses ``action``.

        Checked in this service, not by the caller: the script that asked for
        the flash cannot reach past it. The body is the policy's own, so the
        CLI maps it to exit code 11.
        """
        try:
            policy.check(safety.resolve_net_name(net, action), action)
        except (policy.PolicyDenied, safety.UnidentifiedNet) as refused:
            logger.warning(str(refused))
            self.send_json_response(403, refused.as_dict())
            return True
        return False

    def send_json_response(self, status_code: int, data: Dict[str, Any]):
        """Send JSON response."""
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()

        response_json = json.dumps(data, indent=2)
        self.wfile.write(response_json.encode('utf-8'))

    def send_error_response(self, status_code: int, message: str):
        """Send error response."""
        self.send_json_response(status_code, {
            'error': message,
            'status': 'error'
        })

    def send_failure(self, status_code: int, message: str, *, net=None,
                     text=None, exc=None, reason=None):
        """An error reply that also says why, where that is known.

        Adds ``reason`` and, for a probe that failed rather than a target or
        an image, a ``fault`` object the CLI turns into exit 12. See
        ``lager.debug.failure``.
        """
        net_name = net.get('name') if isinstance(net, dict) else None
        self.send_json_response(status_code, debug_failure.failure_body(
            message, net_name=net_name, text=text, exc=exc, reason=reason))

    def do_GET(self):
        """Handle GET requests."""
        if self.path == '/health':
            # Health check endpoint
            self.send_json_response(200, {
                'status': 'healthy',
                'version': SERVICE_VERSION,
                'features': list(SERVICE_FEATURES),
                'uptime': time.time() - start_time,
            })
        elif self.path == '/health/detailed':
            # Detailed health check endpoint with connection state
            try:
                gdbserver_status = get_jlink_gdbserver_status()

                # Get GDB controller cache stats
                from lager.debug.gdb import _gdb_controller_cache, _gdb_use_counts
                gdb_controllers = len(_gdb_controller_cache)
                max_use_count = max(_gdb_use_counts.values()) if _gdb_use_counts else 0

                uptime_seconds = time.time() - start_time
                uptime_days = uptime_seconds / 86400

                health_data = {
                    'status': 'healthy',
                    'version': SERVICE_VERSION,
                    'features': list(SERVICE_FEATURES),
                    'jlink_gdbserver_running': gdbserver_status['running'],
                    'jlink_gdbserver_pid': gdbserver_status.get('pid'),
                    'gdb_controllers_cached': gdb_controllers,
                    'gdb_max_use_count': max_use_count,
                    'service_uptime_seconds': uptime_seconds,
                    'service_uptime_days': uptime_days,
                    'active_connections': len(active_connections),
                }

                # Warnings for operational issues
                warnings = []
                if uptime_days > 7:
                    warnings.append('Service has been running for >7 days, consider restart for consistency')
                if max_use_count >= 8:
                    warnings.append(f'GDB controller used {max_use_count} times, nearing refresh threshold')
                if gdb_controllers > 3:
                    warnings.append(f'{gdb_controllers} GDB controllers cached, may indicate multiple devices')

                if warnings:
                    health_data['warnings'] = warnings

                self.send_json_response(200, health_data)
            except Exception as e:
                logger.error(f"Error getting detailed health: {e}", exc_info=True)
                self.send_error_response(500, str(e))
        elif self.path == '/status':
            # Debug status endpoint
            try:
                gdbserver_status = get_jlink_gdbserver_status()

                with connections_lock:
                    conn_list = list(active_connections.keys())

                self.send_json_response(200, {
                    'jlink_gdbserver': gdbserver_status,
                    'active_connections': conn_list,
                })
            except Exception as e:
                logger.error(f"Error getting status: {e}", exc_info=True)
                self.send_error_response(500, str(e))
        elif self.path == '/debug/images' or self.path.startswith('/debug/images?'):
            self.handle_images()
        else:
            self.send_error_response(404, 'Not Found')

    def handle_images(self):
        """The image lager last wrote to each debug net (``lager.util.dut_images``)."""
        from urllib.parse import parse_qs, urlsplit
        query = parse_qs(urlsplit(self.path).query)
        net = (query.get('net') or [None])[0]
        try:
            if net:
                self.send_json_response(200, {'net': net, 'image': image_record.read(net)})
            else:
                self.send_json_response(200, {'images': image_record.read()})
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Error reading the image record: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def do_POST(self):
        """Handle POST requests."""
        try:
            # Parse request body
            try:
                content_length = int(self.headers.get('Content-Length', 0))
            except (TypeError, ValueError):
                content_length = -1
            if content_length < 0:
                # A negative length would make rfile.read() wait for EOF.
                self.send_error_response(400, 'Invalid Content-Length header')
                return
            if content_length == 0:
                self.send_error_response(400, 'Empty request body')
                return

            body = self.rfile.read(content_length)
            try:
                request_data = json.loads(body.decode('utf-8'))
            except UnicodeDecodeError as e:
                self.send_error_response(400, f'Request body is not UTF-8: {e}')
                return
            if not isinstance(request_data, dict):
                self.send_error_response(400, 'Request body must be a JSON object')
                return

            # Route to appropriate handler. The probe-driving endpoints run
            # whole under the probe lock (see _PROBE_LOCKED_ENDPOINTS).
            operation = _PROBE_LOCKED_ENDPOINTS.get(self.path)
            if operation is not None:
                handler = getattr(self, f'handle_{operation}')
                try:
                    with probe_lock(_lock_serial(request_data), operation):
                        handler(request_data)
                except ProbeBusyError as busy:
                    logger.warning(str(busy))
                    self.send_failure(503, str(busy), reason=debug_failure.PROBE_BUSY)
            elif self.path == '/debug/info':
                self.handle_info(request_data)
            elif self.path == '/debug/status':
                self.handle_debug_status(request_data)
            elif self.path == '/debug/rtt':
                self.handle_rtt(request_data)
            else:
                self.send_error_response(404, f'Unknown endpoint: {self.path}')

        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON: {e}")
            self.send_error_response(400, f'Invalid JSON: {e}')
        except Exception as e:
            logger.error(f"Unexpected error: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def _get_jlink_script_from_net(self, net):
        """Resolve jlink_script: POST net body first, then saved_nets via NetsCache."""
        if not net:
            return None
        embedded = net.get('jlink_script')
        if isinstance(embedded, str) and embedded.strip():
            return embedded
        net_name = net.get('name')
        if not net_name:
            return None
        try:
            from lager.cache import get_nets_cache
            saved_net = get_nets_cache().find_by_name(net_name)
            if saved_net:
                return saved_net.get('jlink_script')
        except Exception as e:
            logger.warning(f'Failed to look up jlink_script from NetsCache: {e}')
        return None

    def handle_connect(self, data: Dict[str, Any]):
        """Handle debug connect — start the right backend for *net*'s probe.

        J-Link probes start ``JLinkGDBServer``; everything else starts OpenOCD.
        The HTTP response shape is identical in both cases so the CLI doesn't
        care which backend is running.
        """
        # Bound before the try so the error handler below can name the script
        # even when the failure happens before resolution reaches it.
        script_file_path = None

        try:
            import base64

            net = data.get('net', {})
            device_type = _resolve_device_type(net)
            speed = data.get('speed', 'adaptive')
            force = data.get('force', False)
            halt = data.get('halt', False)
            transport = _transport_or_reject(data)
            gdb = data.get('gdb', True)  # Default to starting GDB server
            backend = resolve_backend(net)
            (
                serial,
                slot,
                default_gdb_port,
                _default_swo_port,
                _default_telnet_port,
                default_rtt_port,
            ) = _resolve_probe(net)
            serial = _serial_or_reject(serial)
            openocd_telnet_port, openocd_tcl_port = _openocd_ports_for_slot(slot)
            # Only honour an explicit override; absence => use the slot allocator.
            gdb_port = _port_or_reject(data, 'gdb_port', default_gdb_port)
            rtt_telnet_port = _port_or_reject(
                data, 'rtt_telnet_port', default_rtt_port)
            # SWO and Telnet always sit at gdb_port + 1 / + 2. This holds whether
            # gdb_port came from the slot allocator (where the helpers guarantee
            # the relationship) or from a user override (where we must shift the
            # auxiliary ports to match, otherwise JLinkGDBServer's hardcoded
            # defaults 2332/2333 would collide with the next slot).
            swo_port = _port_or_reject(data, 'swo_port', gdb_port + 1)
            telnet_port = _port_or_reject(data, 'telnet_port', gdb_port + 2)

            # Resolve the user-supplied script/config file for whichever backend
            # we're about to start. ``jlink_script`` is used by J-Link;
            # ``openocd_config`` is used by OpenOCD. Both follow the same
            # POST-body-first, NetsCache-second resolution.
            script_file_path = None
            openocd_config_path = None
            if backend == BACKEND_JLINK:
                jlink_script = data.get('jlink_script') or self._get_jlink_script_from_net(net)
                if jlink_script:
                    try:
                        import os
                        from lager.debug import probes as _cprobes
                        from lager.debug.api import (
                            _net_slug as _cnet_slug,
                            SCRIPT_NAME_TEMPLATE as _CSCRIPT_NAME,
                        )
                        script_content = base64.b64decode(jlink_script)
                        # Per net -- a shared path meant this connect's script
                        # was picked up by operations on every other net too,
                        # and outlived this session (issue #195). Joined inline
                        # so the containment check lands in this function.
                        _cslug = _cnet_slug(net.get('name'))
                        if not _cslug:
                            raise ValueError('connect has no net name to scope the script to')
                        script_file_path = os.path.normpath(os.path.join(
                            _cprobes.RUNTIME_DIR, _CSCRIPT_NAME.format(_cslug)))
                        if not script_file_path.startswith(
                                _cprobes.RUNTIME_DIR + os.sep):
                            raise ValueError(
                                f'refusing a path outside {_cprobes.RUNTIME_DIR!r}')
                        with open(script_file_path, 'wb') as f:
                            f.write(script_content)
                        logger.info(f'Wrote J-Link script for net {net.get("name")} '
                                    f'to {script_file_path}')
                    except Exception as e:
                        logger.warning(f'Failed to write J-Link script file: {e}')
                        script_file_path = None
            else:  # OpenOCD
                openocd_b64 = data.get('openocd_config')
                if openocd_b64:
                    # POST body wins — write it through the same helper so the
                    # NetsCache fallback inside _get_openocd_config_file still
                    # works on later requests in the same session.
                    try:
                        content = base64.b64decode(openocd_b64)
                        with open(OPENOCD_CONFIG_TEMP_PATH, 'wb') as f:
                            f.write(content)
                        openocd_config_path = OPENOCD_CONFIG_TEMP_PATH
                        logger.info(f'Wrote OpenOCD config to {openocd_config_path}')
                    except Exception as e:
                        logger.warning(f'Failed to write OpenOCD config: {e}')
                if openocd_config_path is None:
                    openocd_config_path = _get_openocd_config_file(net)

            # Check if a server is already running for *this* probe (correct
            # backend). If the wrong backend is running for this probe slot —
            # e.g. user reconfigured a probe — force a restart.
            if backend == BACKEND_OPENOCD:
                status = get_openocd_status(serial=serial)
            else:
                status = get_jlink_gdbserver_status(serial=serial)
            if status['running'] and not force:
                # Verify the running server matches the requested device
                net_name = net.get('name', 'unknown')
                connection_id = f"{net_name}:{device_type}"
                with connections_lock:
                    existing = active_connections.get(connection_id)

                # A server started before transport was tracked ran SWD.
                if (existing and existing.get('device') == device_type
                        and existing.get('transport', 'SWD') == transport):
                    # Same device, reuse existing connection
                    server_label = 'OpenOCD' if backend == BACKEND_OPENOCD else 'JLinkGDBServer'
                    logger.info(f'Reusing existing {server_label} connection (PID {status["pid"]})')
                    self.send_json_response(200, {
                        'status': 'connected',
                        'device': device_type,
                        'probe': net.get('instrument'),
                        'serial': serial,
                        'backend': backend,
                        'transport': transport,
                        'message': f'{server_label} ready for operations',
                        'pid': status['pid'],
                        'gdb_server': {
                            'status': 'already_running',
                            'gdb_port': gdb_port,
                            'swo_port': swo_port if backend == BACKEND_JLINK else None,
                            'telnet_port': telnet_port if backend == BACKEND_JLINK else openocd_telnet_port,
                            'tcl_port': openocd_tcl_port if backend == BACKEND_OPENOCD else None,
                            'rtt_telnet_port': rtt_telnet_port,
                            'pid': status['pid']
                        }
                    })
                    return
                else:
                    # Different device or transport, or unknown state --
                    # restart this probe's server.
                    logger.info(
                        f'Existing {backend} server does not match requested device '
                        f'{device_type} over {transport}, restarting'
                    )
                    if backend == BACKEND_OPENOCD:
                        stop_openocd(serial=serial, tcl_port=openocd_tcl_port)
                    else:
                        stop_jlink_gdbserver(serial=serial)
                    time.sleep(0.3)

            # Stop existing connection if force=True
            if status['running'] and force:
                logger.info(f'Force reconnect: stopping existing {backend} server')
                if backend == BACKEND_OPENOCD:
                    stop_openocd(serial=serial, tcl_port=openocd_tcl_port)
                else:
                    stop_jlink_gdbserver(serial=serial)
                time.sleep(0.3)  # Give hardware time to settle

            # Always stop the *other* backend on the same probe slot, in case
            # the probe was previously bound to it. This prevents the new
            # OpenOCD process from failing because JLinkGDBServer still owns
            # the GDB port (or vice versa).
            if backend == BACKEND_OPENOCD:
                stop_jlink_gdbserver(serial=serial)
            else:
                stop_openocd(serial=serial, tcl_port=openocd_tcl_port)

            # Start the backend
            logger.info(
                f'Starting {backend} gdbserver for device {device_type}, speed {speed}, '
                f'transport {transport}, '
                f'probe serial={serial or "<any>"}, gdb_port={gdb_port}, '
                f'rtt_port={rtt_telnet_port}'
            )
            if backend == BACKEND_OPENOCD:
                result = start_openocd_gdbserver(
                    device=device_type,
                    address=(net or {}).get('address'),
                    speed=speed,
                    transport=transport,
                    halt=halt,
                    gdb_port=gdb_port,
                    telnet_port=openocd_telnet_port,
                    tcl_port=openocd_tcl_port,
                    rtt_telnet_port=rtt_telnet_port,
                    serial=serial,
                    openocd_config=openocd_config_path,
                    probe_channel=_resolve_probe_channel(net or {}),
                )
                # Normalise the response so the JSON shape stays identical:
                # JLink returns swo_port + telnet_port; OpenOCD returns
                # openocd's own telnet/tcl ports. The CLI only uses gdb_port
                # and rtt_telnet_port from this struct, so the extras are
                # informational.
                result.setdefault('swo_port', None)
                # ``telnet_port`` already set by start_openocd_gdbserver to the
                # OpenOCD telnet port — fine to leave as-is.
            else:
                result = start_jlink_gdbserver(
                    device=device_type,
                    speed=speed,
                    transport=transport,
                    halt=halt,
                    gdb_port=gdb_port,
                    swo_port=swo_port,
                    telnet_port=telnet_port,
                    rtt_telnet_port=rtt_telnet_port,
                    serial=serial,
                    script_file=script_file_path,
                )

            # Track connection (thread-safe)
            net_name = net.get('name', 'unknown')
            connection_id = f"{net_name}:{device_type}"
            with connections_lock:
                active_connections[connection_id] = {
                    'timestamp': time.time(),
                    'device': device_type,
                    'backend': backend,
                    'transport': transport,
                    'pid': result['pid'],
                    'serial': serial,
                    'gdb_port': gdb_port,
                    'swo_port': swo_port if backend == BACKEND_JLINK else None,
                    'telnet_port': telnet_port if backend == BACKEND_JLINK else openocd_telnet_port,
                    'tcl_port': openocd_tcl_port if backend == BACKEND_OPENOCD else None,
                    'rtt_telnet_port': rtt_telnet_port,
                }

            server_label = 'OpenOCD' if backend == BACKEND_OPENOCD else 'JLinkGDBServer'
            logger.info(f'{server_label} started successfully (PID {result["pid"]})')
            self.send_json_response(200, {
                'status': 'connected',
                'device': device_type,
                'probe': net.get('instrument'),
                'serial': serial,
                'backend': backend,
                'transport': transport,
                'message': f'{server_label} started successfully',
                'pid': result['pid'],
                'gdb_server': {
                    'status': 'started',
                    'gdb_port': gdb_port,
                    'swo_port': swo_port if backend == BACKEND_JLINK else None,
                    'telnet_port': telnet_port if backend == BACKEND_JLINK else openocd_telnet_port,
                    'tcl_port': openocd_tcl_port if backend == BACKEND_OPENOCD else None,
                    'rtt_telnet_port': rtt_telnet_port,
                    'pid': result['pid']
                }
            })

        except BadDebugRequest as e:
            # These are all checked at the top of the handler, before anything
            # is stopped or started, so there is no tracking state to unwind
            # the way the generic path below has to.
            logger.warning(f'Refusing malformed connect request: {e}')
            self.send_error_response(400, str(e))
            return

        except Exception as e:
            logger.error(f"Connect failed: {e}", exc_info=True)

            # Drop tracking state for this net before answering.
            #
            # A failed connect used to leave `active_connections` holding the
            # PID of a server we had just killed on the way in, plus a pidfile
            # for a process that never started. Every later command on this net
            # then matched that dead entry and reported "Failed to connect to
            # target device" -- one failure wedged the net until someone
            # cleaned up by hand. Clearing here means a failure costs you the
            # one command, not the session.
            try:
                net_name = net.get('name', 'unknown')
                with connections_lock:
                    active_connections.pop(f"{net_name}:{device_type}", None)
            except Exception:
                logger.exception('failed to clear connection tracking after a failed connect')
            try:
                _clear_stale_pidfile(backend, serial)
            except Exception:
                logger.exception('failed to clear the pidfile after a failed connect')

            # Provide more specific error messages based on the exception
            error_msg = str(e)
            original_error = error_msg
            busy_reason = None
            if "Could not connect to target" in error_msg or "Connecting to target failed" in error_msg:
                error_msg = "Failed to connect to target device. Check that debug probe is connected and target is powered."
                # Name the contention when that is what this is. Starting a
                # second server against a probe another one already owns is a
                # different problem from a loose cable, and the generic message
                # sent people to check cabling on a perfectly good bench.
                try:
                    running, holder_pid, _backend = _gdbserver_running_for_net(net, serial)
                except Exception:
                    running, holder_pid = False, None
                if running:
                    busy_reason = debug_failure.PROBE_BUSY
                    error_msg = (
                        f"Debug probe {serial or ''} is already held by a running "
                        f"gdbserver (PID {holder_pid}). Stop it first with "
                        f"`lager debug <net> disconnect`, or pass --force-reconnect "
                        f"to take the probe over.".replace('  ', ' ')
                    )
                elif script_file_path:
                    # By this point the attach was retried WITHOUT the script and
                    # still failed, so the script is not the whole story -- but it
                    # is the single most likely thing to have made this target
                    # unattachable, and naming it turns a suspected dead board
                    # into a one-line diagnosis. Issue #195.
                    error_msg += (
                        f" A J-Link script is configured for this net "
                        f"({script_file_path}); the attach was retried without it "
                        f"and still failed. If the target is blank, note that a "
                        f"script defining InitTarget() replaces the device "
                        f"built-in that brings up a blank part. Remove it with "
                        f"`lager nets remove-script <net> --box <BOX>`."
                    )
            elif "No J-Link device found" in error_msg or "JLinkGDBServerCLExe not found" in error_msg:
                error_msg = "JLinkGDBServer not found. Check that J-Link is installed on box."
            elif "device" in error_msg.lower() and "not found" in error_msg.lower():
                error_msg = f"Unknown device type '{device_type}'. Check net configuration."

            self.send_failure(500, error_msg, net=net, text=original_error, exc=e,
                              reason=busy_reason)

    def handle_disconnect(self, data: Dict[str, Any]):
        """Handle debug disconnect command — stop the running gdbserver.

        The ``keep_jlink_running`` flag retains its name for backwards
        compatibility but applies to both backends: when True we leave the
        gdbserver running so an external GDB client can stay connected.
        """
        try:
            keep_running = data.get('keep_jlink_running', False)
            net = data.get('net', {})
            backend = resolve_backend(net)
            serial, slot, gdb_port, _swo_port, _telnet_port, rtt_telnet_port = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)
            server_label = 'OpenOCD' if backend == BACKEND_OPENOCD else 'JLinkGDBServer'

            if not keep_running:
                logger.info(f'Stopping {server_label} (serial={serial or "<any>"})')
                if backend == BACKEND_OPENOCD:
                    stop_openocd(serial=serial, tcl_port=openocd_tcl_port)
                else:
                    stop_jlink_gdbserver(serial=serial)

            # Clear connection tracking (thread-safe)
            try:
                device_type = _resolve_device_type(net)
            except ValueError:
                device_type = 'unknown'
            connection_id = f"{net.get('name', 'default')}:{device_type}"
            with connections_lock:
                active_connections.pop(connection_id, None)

            # The script belongs to the session, not to the box. Dropping it here
            # is what stops it reaching operations that never asked for one -- a
            # test suite that configures a script and exits used to leave the
            # bench running under it indefinitely. Only when the session is
            # actually ending: --keep-jlink-running means GDB is still attached.
            if not keep_running:
                clear_script_file(net.get('name'))

            message = f'{server_label} still running' if keep_running else f'{server_label} stopped'
            self.send_json_response(200, {
                'status': 'disconnected',
                'message': message,
                'serial': serial,
                'backend': backend,
                'gdb_port': gdb_port,
                'rtt_telnet_port': rtt_telnet_port,
            })

        except Exception as e:
            logger.error(f"Disconnect failed: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def handle_reset(self, data: Dict[str, Any]):
        """Handle debug reset — backend-aware."""
        try:
            halt = data.get('halt', False)
            net = data.get('net') or {}
            if self.refused_by_policy(net, 'reset'):
                return
            backend = resolve_backend(net)
            serial, slot, _gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)

            if backend == BACKEND_OPENOCD:
                # OpenOCD path: drive the running daemon through its TCL/RPC
                # port. No JLinkExe-style process bouncing required.
                if not get_openocd_status(serial=serial)['running']:
                    self.send_error_response(400, 'No debugger connection found')
                    return
                try:
                    rpc = OpenOcdRpc(port=openocd_tcl_port)
                    out = rpc.reset(halt=halt)
                except OpenOcdRpcError as exc:
                    self.send_failure(500, str(exc), net=net, exc=exc)
                    return
                logger.info(f'[RESET] OpenOCD reset complete, halt={halt}')
                self.send_json_response(200, {
                    'status': 'reset_complete',
                    'halt': halt,
                    'output': [out] if out else [],
                    'backend': BACKEND_OPENOCD,
                })
                return

            # ---- J-Link path (unchanged) ----------------------------------
            gdbserver_status = get_jlink_gdbserver_status(serial=serial)
            if not gdbserver_status['running']:
                self.send_error_response(400, 'No debugger connection found')
                return

            pid = gdbserver_status.get('pid')
            if not pid:
                self.send_error_response(400, 'No debugger connection found')
                return

            try:
                with open(f'/proc/{pid}/cmdline', 'rb') as f:
                    cmdline = [part.decode() for part in f.read().split(b'\x00')]
            except (OSError, IOError) as e:
                logger.error(f"Failed to read process cmdline: {e}")
                self.send_error_response(400, 'No debugger connection found')
                return

            try:
                jlink = JLink(cmdline, script_file=_get_script_file(net), serial=serial)
            except (ValueError, KeyError) as e:
                logger.error(f"Failed to create JLink from cmdline: {e}")
                raise JLinkNotRunning()

            reset_output = list(jlink.reset(halt))
            logger.info(f"[RESET] J-Link reset complete, halt={halt}")

            self.send_json_response(200, {
                'status': 'reset_complete',
                'halt': halt,
                'output': reset_output,
                'backend': BACKEND_JLINK,
            })

        except JLinkNotRunning:
            self.send_error_response(400, 'No debugger connection found')
        except Exception as e:
            logger.error(f"Reset failed: {e}", exc_info=True)
            self.send_failure(500, str(e), net=data.get('net') or {}, exc=e)

    def handle_halt(self, data: Dict[str, Any]):
        """Handle debug halt: stop the core where it is. OpenOCD only.

        The HTTP twin of ``DebugNet.halt()``. Not ``/debug/reset`` with
        ``halt``: that runs ``reset halt``, which pulses nRESET, while this
        sends OpenOCD's bare ``halt``, so nRESET is never touched. That
        matters on parts that execute in place out of QSPI.

        J-Link has no halt-in-place primitive (its resets reset first), so a
        J-Link net gets a 400 that points at a halt-first .JLinkScript.
        """
        try:
            net = data.get('net') or {}
            if self.refused_by_policy(net, 'halt'):
                return
            backend = resolve_backend(net)
            if backend != BACKEND_OPENOCD:
                self.send_error_response(
                    400,
                    f"halt is OpenOCD-only, and debug net '{net.get('name', '?')}' "
                    f"uses the J-Link backend, which has no halt-in-place "
                    f"primitive (its resets reset first). Connect with a "
                    f"halt-first .JLinkScript instead.",
                )
                return

            serial, slot, _gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)
            if not get_openocd_status(serial=serial)['running']:
                self.send_error_response(400, 'No debugger connection found')
                return
            try:
                out = OpenOcdRpc(port=openocd_tcl_port).halt()
            except OpenOcdRpcError as exc:
                self.send_error_response(500, str(exc))
                return
            logger.info('[HALT] OpenOCD halt complete')
            self.send_json_response(200, {
                'status': 'halt_complete',
                'output': [out] if out else [],
                'backend': BACKEND_OPENOCD,
            })

        except Exception as e:
            logger.error(f"Halt failed: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def handle_flash(self, data: Dict[str, Any]):
        """Handle debug flash — backend-aware.

        J-Link: uses ``JLinkExe`` (``flash_device``), which requires the
        gdbserver to release its USB handle. We don't enforce an existing
        gdbserver — if /debug/erase just stopped it for DA1469x we flash
        anyway.

        OpenOCD: programs over the already-running daemon's TCL/RPC port,
        no process bouncing. How -- OpenOCD's own ``program``, or the
        RAM-resident flash_loader for a DA1469x -- is decided by
        ``lager.debug.openocd_flash``, shared with ``DebugNet.flash()``.
        """
        try:
            import base64
            import tempfile
            import os

            net = data.get('net', {})
            if self.refused_by_policy(net, 'flash'):
                return
            try:
                safety.check_destructive(net, 'flash')
            except safety.DestructiveOperationRefused as refused:
                logger.warning(str(refused))
                # The refusal's reason lets the CLI exit 11 (policy_denied).
                self.send_json_response(403, {**refused.as_dict(), 'status': 'error'})
                return
            device_type = _resolve_device_type(net)
            backend = resolve_backend(net)
            serial, slot, gdb_port, swo_port, telnet_port, rtt_telnet_port = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)

            # OpenOCD path: program via TCL/RPC, no JLinkExe-style bouncing.
            if backend == BACKEND_OPENOCD:
                hexfile = data.get('hexfile')
                elffile = data.get('elffile')
                binfile = data.get('binfile')
                temp_files = []
                flash_path = None
                flash_address = None
                try:
                    if hexfile:
                        content = base64.b64decode(hexfile['content'])
                        with tempfile.NamedTemporaryFile(mode='wb', suffix='.hex', delete=False) as f:
                            f.write(content)
                            temp_files.append(f.name)
                            flash_path = f.name
                    elif elffile:
                        content = base64.b64decode(elffile['content'])
                        with tempfile.NamedTemporaryFile(mode='wb', suffix='.elf', delete=False) as f:
                            f.write(content)
                            temp_files.append(f.name)
                            flash_path = f.name
                    elif binfile:
                        content = base64.b64decode(binfile['content'])
                        flash_address = binfile.get('address', 0)
                        with tempfile.NamedTemporaryFile(mode='wb', suffix='.bin', delete=False) as f:
                            f.write(content)
                            temp_files.append(f.name)
                            flash_path = f.name
                    else:
                        raise ValueError('No firmware file provided')

                    if not get_openocd_status(serial=serial)['running']:
                        self.send_error_response(
                            400,
                            'OpenOCD is not running; call /debug/connect first',
                        )
                        return

                    # ``device=`` lets the RPC layer refuse a generic
                    # ``program`` for a part it cannot flash, should
                    # anything ever bypass the dispatch below.
                    rpc = OpenOcdRpc(
                        port=openocd_tcl_port, timeout=FLASH_RPC_TIMEOUT_S,
                        device=device_type,
                    )

                    # The DA1469x-vs-generic decision is
                    # ``openocd_flash``'s, shared with the Net API
                    # (``DebugNet.flash``), so ``lager debug <net> flash``
                    # and ``dbg.flash()`` cannot take different paths for
                    # one target. ``flash_address`` is the CLI value from
                    # ``--bin <file>,<addr>`` (set above for the binfile
                    # branch; ``None`` for hex/elf) -- an absolute XIP
                    # address on a DA1469x, as on the J-Link path; the
                    # dispatch derives the loader's flash-relative offset.
                    try:
                        flash_output = []
                        for line in flash_target(
                            rpc, device_type, flash_path, address=flash_address,
                        ):
                            logger.info('[FLASH] %s', line)
                            flash_output.append(line)
                    except FLASH_ERRORS as exc:
                        self.send_failure(500, str(exc), net=net, exc=exc)
                        return

                    if is_da1469x(device_type):
                        # Drop the active connection entry so the next
                        # ``/debug/connect`` re-initialises cleanly -- the
                        # loader's software reset leaves the chip running
                        # its bootrom, which puts it in a fresh state for
                        # any following ``gdbserver --rtt`` attach. Mirrors
                        # the J-Link DA1469x post-flash bookkeeping below.
                        connection_id = f"{net.get('name', 'unknown')}:{device_type}"
                        with connections_lock:
                            active_connections.pop(connection_id, None)
                    else:
                        logger.info('[FLASH] OpenOCD program complete')

                    verified, verify_note = debug_failure.verify_outcome(flash_output)
                    image = _record_flash(
                        net, data, flash_path,
                        'hex' if hexfile else 'elf' if elffile else 'bin',
                        flash_address, verified)
                    self.send_json_response(200, {
                        'status': 'flash_complete',
                        'output': flash_output,
                        'backend': BACKEND_OPENOCD,
                        # A failed OpenOCD flash raises and answers 500.
                        'programmed': True,
                        'error': None,
                        'verified': verified,
                        'verify_note': verify_note,
                        'image': image,
                    })
                    return
                finally:
                    for temp_file in temp_files:
                        try:
                            os.unlink(temp_file)
                        except OSError:
                            pass

            # ---- J-Link path (unchanged below this point) -----------------
            gdbserver_status = get_jlink_gdbserver_status(serial=serial)
            if gdbserver_status['running']:
                try:
                    from lager.debug.gdb import get_controller
                    gdbmi = get_controller(device=device_type, port=gdb_port)

                    test_responses = gdbmi.write('monitor version', timeout_sec=2.0, raise_error_on_timeout=False)
                    connection_ok = False
                    for resp in test_responses:
                        if resp.get('type') in ('console', 'result', 'done'):
                            connection_ok = True
                            break

                    if not connection_ok:
                        logger.warning(
                            'GDB health check did not return expected response, but continuing since J-Link is running'
                        )

                except Exception as e:
                    logger.warning(f'GDB health check failed: {e}, but continuing since J-Link is running')
            else:
                logger.info(
                    '[FLASH] No GDB server; proceeding with JLinkExe-only flash'
                )

            hexfile = data.get('hexfile')
            elffile = data.get('elffile')
            binfile = data.get('binfile')
            verbose = data.get('verbose', False)

            temp_files = []
            hexfiles = []
            binfiles = []
            elffiles = []

            try:
                if hexfile:
                    # Decode and write hex file
                    content = base64.b64decode(hexfile['content'])
                    with tempfile.NamedTemporaryFile(mode='wb', suffix='.hex', delete=False) as f:
                        f.write(content)
                        temp_files.append(f.name)
                        hexfiles.append(f.name)

                elif elffile:
                    # Decode and write elf file
                    content = base64.b64decode(elffile['content'])
                    with tempfile.NamedTemporaryFile(mode='wb', suffix='.elf', delete=False) as f:
                        f.write(content)
                        temp_files.append(f.name)
                        elffiles.append(f.name)

                elif binfile:
                    # Decode and write bin file
                    content = base64.b64decode(binfile['content'])
                    address = binfile.get('address', 0x08000000)
                    with tempfile.NamedTemporaryFile(mode='wb', suffix='.bin', delete=False) as f:
                        f.write(content)
                        temp_files.append(f.name)
                        binfiles.append((f.name, address))

                else:
                    raise ValueError("No firmware file provided")

                # Ensure J-Link script temp file exists for flash operation.
                #
                # A script in the POST body wins, exactly as it does for
                # /debug/connect. The client only recently began sending one;
                # without it the resolution ladder's last resort is a single
                # shared temp file written by whichever net connected most
                # recently, so flashing net A could quietly run net B's
                # script. Folding it into `net` reuses the existing ladder
                # rather than duplicating the decode here.
                body_script = data.get('jlink_script')
                script_net = net
                if body_script and isinstance(net, dict):
                    script_net = {**net, 'jlink_script': body_script}
                script_path = _get_script_file(script_net)

                # Call flash_device with correct parameters
                # files parameter is a tuple: (hexfiles, binfiles, elffiles)
                # use_gdb: True for fast mode (1.6s), False for verbose mode (2-3s)
                # Collect all output from the flash_device generator
                flash_output = []
                files = (hexfiles, binfiles, elffiles)
                # "run": false is `lager debug flash --halt`: the CLI halts the
                # core afterwards, so the new firmware must not run meanwhile.
                # A client that predates the key sends none and gets a run.
                flash_steps = iter(flash_device(
                    files, run_after=data.get('run', True) is not False,
                    mcu=device_type, use_gdb=(not verbose),
                    script_file=script_path, serial=serial,
                    gdb_port=gdb_port, rtt_telnet_port=rtt_telnet_port,
                    swo_port=swo_port, telnet_port=telnet_port,
                    require_evidence=data.get('require_evidence'),
                ))
                # Driven by hand, not with `for`, to keep the generator's
                # return value: the line showing nothing was programmed, or
                # None. The endpoint answers 200 either way.
                failure = None
                while True:
                    try:
                        output = next(flash_steps)
                    except StopIteration as done:
                        failure = done.value
                        break
                    logger.info(f"[FLASH] {output}")  # Log flash progress
                    flash_output.append(output)  # Collect for client

                # DA1469x post-flash may stop JLinkGDBServer for this probe;
                # drop only this probe's tracking entry so siblings keep their state.
                if is_da1469x(device_type):
                    connection_id = f"{net.get('name', 'unknown')}:{device_type}"
                    with connections_lock:
                        active_connections.pop(connection_id, None)

                # `programmed` / `error` let the CLI stop reading the log for
                # a verdict. Older CLIs ignore them and still read the log.
                # `reason` / `fault` say why it failed (lager.debug.failure),
                # `verified` whether the read-back compare passed, and
                # `image` what is now recorded as on the target.
                reply = {
                    'status': 'flash_complete',
                    'output': flash_output,  # Include verbose output
                    'programmed': failure is None,
                    'error': failure,
                }
                if failure is None:
                    verified, verify_note = debug_failure.verify_outcome(flash_output)
                    if hexfiles:
                        flashed, fmt, load_address = hexfiles[0], 'hex', None
                    elif elffiles:
                        flashed, fmt, load_address = elffiles[0], 'elf', None
                    else:
                        (flashed, load_address), fmt = binfiles[0], 'bin'
                    reply['verified'] = verified
                    reply['verify_note'] = verify_note
                    reply['image'] = _record_flash(net, data, flashed, fmt,
                                                   load_address, verified)
                else:
                    failed = debug_failure.failure_body(
                        failure, net_name=net.get('name') if isinstance(net, dict) else None,
                        text=failure + '\n' + '\n'.join(str(x) for x in flash_output))
                    reply['verified'] = (False if failed.get('reason') == debug_failure.VERIFY_FAILED
                                         else None)
                    for key in ('reason', 'fault'):
                        if key in failed:
                            reply[key] = failed[key]
                self.send_json_response(200, reply)

            finally:
                # Clean up temp files
                for temp_file in temp_files:
                    try:
                        os.unlink(temp_file)
                    except OSError:
                        pass

        except Exception as e:
            logger.error(f"Flash failed: {e}", exc_info=True)
            self.send_failure(500, str(e), net=data.get('net') or {}, exc=e)

    def handle_erase(self, data: Dict[str, Any]):
        """Handle debug erase — backend-aware.

        J-Link: ``chip_erase()`` stops the probe's J-Link processes so
        ``JLinkExe`` can take exclusive USB access; we clear
        active_connections accordingly. Callers don't need to reconnect
        before ``/debug/flash`` (JLinkExe handles its own session).

        OpenOCD: erases over the running daemon's TCL/RPC port -- every
        flash bank, or the flash_loader's QSPI range erase for a DA1469x --
        as decided by ``lager.debug.openocd_flash``, shared with
        ``DebugNet.erase()``. No process bouncing.
        """
        try:
            net = data.get('net', {})
            if self.refused_by_policy(net, 'erase'):
                return
            try:
                safety.check_destructive(net, 'erase')
            except safety.DestructiveOperationRefused as refused:
                logger.warning(str(refused))
                # The refusal's reason lets the CLI exit 11 (policy_denied).
                self.send_json_response(403, {**refused.as_dict(), 'status': 'error'})
                return
            device_type = _resolve_device_type(net)
            speed = data.get('speed', '4000')
            transport = data.get('transport', 'SWD')
            # An explicit range, from ``--erase-start`` / ``--erase-size``.
            # Refused here, before either backend is touched, so a bad range
            # is a 400 that names the problem rather than a probe bounce.
            try:
                erase_start, erase_size = _parse_erase_range(data, device_type)
            except ValueError as bad_range:
                self.send_error_response(400, str(bad_range))
                return
            backend = resolve_backend(net)
            serial, slot, _gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)

            if backend == BACKEND_OPENOCD:
                if not get_openocd_status(serial=serial)['running']:
                    self.send_error_response(
                        400,
                        'OpenOCD is not running; call /debug/connect first',
                    )
                    return
                rpc = OpenOcdRpc(
                    port=openocd_tcl_port, timeout=ERASE_RPC_TIMEOUT_S,
                    device=device_type,
                )
                # Same shared dispatch as /debug/flash and DebugNet.erase:
                # generic targets erase every flash bank; a DA1469x goes
                # through the flash_loader's address-range erase, since
                # ``flash erase_sector`` has no QSPI bank to act on there.
                try:
                    erase_output = []
                    for line in erase_target(
                        rpc, device_type, start=erase_start, length=erase_size,
                    ):
                        logger.info('[ERASE] %s', line)
                        erase_output.append(line)
                except FLASH_ERRORS as exc:
                    self.send_failure(500, str(exc), net=net, exc=exc)
                    return

                if is_da1469x(device_type):
                    connection_id = f"{net.get('name', 'unknown')}:{device_type}"
                    with connections_lock:
                        active_connections.pop(connection_id, None)
                else:
                    logger.info('[ERASE] OpenOCD erase complete')

                # A DA1469x with no range erases only the first MiB of QSPI,
                # so it is a range erase as far as the record goes.
                resolved_range = openocd_erase_range(device_type, erase_start, erase_size)
                image = _record_erase(net, full=resolved_range is None)
                self.send_json_response(200, {
                    'status': 'erase_complete',
                    'output': '\n'.join(erase_output) if erase_output else 'Erase completed',
                    'backend': BACKEND_OPENOCD,
                    'erase_range': _erase_range_report(resolved_range),
                    'image': image,
                })
                return

            # ---- J-Link path (unchanged below this point) -----------------
            script_path = _get_script_file(net)

            # The range to report, resolved BEFORE the erase from the script
            # Commander is about to run under. Resolved afterwards, it once
            # said `default` for an erase that ran the script's range: a
            # disconnect on the same net had cleared the script in between.
            erase_plan = jlink_erase_plan(
                device_type, script_path, start=erase_start, length=erase_size,
            )

            erase_output = list(chip_erase(
                device=device_type,
                speed=speed,
                transport=transport,
                mcu=None,
                script_file=script_path,
                serial=serial,
                start=erase_start,
                length=erase_size,
            ))

            connection_id = f"{net.get('name', 'unknown')}:{device_type}"
            with connections_lock:
                active_connections.pop(connection_id, None)

            # J-Link Commander does not raise when it cannot attach -- it
            # prints and carries on -- so an unvalidated 200 here reported a
            # successful erase on a target that was never reached, and the CLI
            # printed "Erase complete!" over a part it had not touched. The
            # OpenOCD branches above already raise (Da1469xLoaderError /
            # OpenOcdRpcError); this is the J-Link equivalent.
            #
            # Short of a failure line, it needs J-Link's own confirmation: a
            # Commander whose probe was taken by another client, or dropped
            # off USB, can print neither and still exit normally.
            erase_failure = _erase_failure(erase_output, data.get('require_evidence'))
            if erase_failure:
                joined = '\n'.join(erase_output)
                logger.error('[ERASE] %s: %s', device_type, erase_failure)
                self.send_failure(
                    500,
                    f'Erase failed: {erase_failure}; nothing was erased.\n' + joined,
                    net=net, text=erase_failure + '\n' + joined,
                )
                return

            image = _record_erase(net, full=erase_plan is None)
            self.send_json_response(200, {
                'status': 'erase_complete',
                'output': '\n'.join(erase_output) if erase_output else 'Erase completed',
                'backend': BACKEND_JLINK,
                'erase_range': _erase_range_report(erase_plan),
                'image': image,
            })

        except Exception as e:
            logger.error(f"Erase failed: {e}", exc_info=True)
            self.send_failure(500, str(e), net=data.get('net') or {}, exc=e)

    def handle_memrd(self, data: Dict[str, Any]):
        """Handle memory read — backend-aware.

        J-Link: uses J-Link Commander (mem8) directly instead of GDB MI to
        avoid "Truncated register" errors on some Cortex-M33 devices.

        OpenOCD: dispatches ``mdb <addr> <length>`` over the running
        daemon's TCL/RPC port and parses the response.
        """
        try:
            start_addr = data.get('start_addr')
            length = data.get('length', 256)
            no_reset = bool(data.get('no_reset', False))

            if start_addr is None:
                self.send_error_response(400, 'Missing start_addr parameter')
                return

            net = data.get('net') or {}
            backend = resolve_backend(net)
            serial, slot, _gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)

            if backend == BACKEND_OPENOCD:
                if not get_openocd_status(serial=serial)['running']:
                    self.send_error_response(400, 'No debugger connection found')
                    return
                try:
                    rpc = OpenOcdRpc(port=openocd_tcl_port, timeout=30)
                    memory_data = rpc.read_memory(start_addr, length)
                except OpenOcdRpcError as exc:
                    self.send_error_response(500, str(exc))
                    return
                if not memory_data:
                    self.send_error_response(500, 'Memory read returned no data')
                    return
                self.send_json_response(200, {
                    'status': 'read_complete',
                    'address': hex(start_addr),
                    'length': length,
                    'data': memory_data.hex(),
                    'backend': BACKEND_OPENOCD,
                })
                return

            # ---- J-Link path (unchanged below this point) -----------------
            gdbserver_status = get_jlink_gdbserver_status(serial=serial)
            if not gdbserver_status['running']:
                self.send_error_response(400, 'No debugger connection found')
                return

            # Get the cmdline from the running gdbserver process
            pid = gdbserver_status.get('pid')
            if not pid:
                self.send_error_response(400, 'No debugger connection found')
                return

            try:
                with open(f'/proc/{pid}/cmdline', 'rb') as f:
                    cmdline = [part.decode() for part in f.read().split(b'\x00')]
            except (OSError, IOError) as e:
                logger.error(f"Failed to read process cmdline: {e}")
                self.send_error_response(400, 'Cannot determine J-Link configuration')
                return

            # Create JLink instance from the running GDB server's configuration
            try:
                jlink = JLink(cmdline, script_file=_get_script_file(net), serial=serial)
            except (ValueError, KeyError) as e:
                logger.error(f"Failed to create JLink from cmdline: {e}")
                self.send_error_response(500, f"Failed to initialize J-Link: {e}")
                return

            # Read memory using J-Link Commander (bypasses GDB entirely).
            # --no-reset maps to reset_halt=False so the DA1469x reset+halt is
            # skipped; None lets jlink honour LAGER_DA1469_MEMRD_RESET_HALT.
            memory_data = jlink.read_memory(
                start_addr, length, reset_halt=(False if no_reset else None)
            )

            if not memory_data:
                logger.warning('J-Link memory read of %d bytes at %#x returned no data',
                               length, start_addr)
                self.send_error_response(500, "Memory read returned no data")
                return

            # Convert bytes to hex string
            memory_hex = memory_data.hex()

            self.send_json_response(200, {
                'status': 'read_complete',
                'address': hex(start_addr),
                'length': length,
                'data': memory_hex,
            })

        except Exception as e:
            logger.error(f"Memory read failed: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def handle_info(self, data: Dict[str, Any]):
        """Handle info command — backend-aware connection state."""
        try:
            net = data.get('net', {})
            device_type = _resolve_device_type(net)
            backend = resolve_backend(net)
            serial, _slot, _gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)

            try:
                arch = get_arch(device_type)
            except Exception:
                arch = 'Unknown'

            if backend == BACKEND_OPENOCD:
                running = get_openocd_status(serial=serial)['running']
            else:
                running = get_jlink_gdbserver_status(serial=serial)['running']

            if not running:
                attached = False
            else:
                attached = target_attached(
                    backend,
                    serial,
                    gdb_port=_gdb_port,
                    tcl_port=openocd_tcl_port_for_slot(_slot),
                    device=device_type,
                    probe=bool(data.get('probe', False)),
                )

            self.send_json_response(200, {
                'net_name': net.get('name', 'unknown'),
                'device': device_type,
                'arch': arch,
                'probe': net.get('instrument', ''),
                'serial': serial,
                'backend': backend,
                'gdbserver_running': running,
                'target_attached': attached,
                # Deprecated alias; see handle_debug_status.
                'connected': running,
            })

        except Exception as e:
            logger.error(f"Info failed: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def handle_debug_status(self, data: Dict[str, Any]):
        """Handle status command — backend-aware."""
        try:
            net = data.get('net') or {}
            backend = resolve_backend(net)
            serial, _slot, _gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)

            if backend == BACKEND_OPENOCD:
                status = get_openocd_status(serial=serial)
            else:
                status = get_jlink_gdbserver_status(serial=serial)

            running = status['running']
            if not running:
                # No session at all, so nothing is attached through one. This
                # is the only cheap case that is definitively False.
                attached = False
            else:
                attached = target_attached(
                    backend,
                    serial,
                    gdb_port=_gdb_port,
                    tcl_port=openocd_tcl_port_for_slot(_slot),
                    device=_resolve_device_type(net),
                    probe=bool(data.get('probe', False)),
                )

            self.send_json_response(200, {
                'gdbserver_running': running,
                'target_attached': attached,
                # Deprecated alias, pinned to its historical meaning: a live
                # server process. Kept so an older CLI against a newer box
                # behaves exactly as it does today rather than silently
                # changing what the field means. New callers read the two
                # fields above.
                'connected': running,
                'pid': status.get('pid') if running else None,
                'serial': serial,
                'backend': backend,
            })

        except Exception as e:
            logger.error(f"Status failed: {e}", exc_info=True)
            self.send_error_response(500, str(e))

    def handle_rtt_probe(self, data: Dict[str, Any]):
        """Report whether the target's RTT control block can be found yet.

        ``lager debug NET gdbserver --rtt-reset`` polls this after the reset,
        in place of a fixed wait, and starts the stream once it answers
        ``found: true``. One poll is one scan of the search range:

        * J-Link: ``detect_and_configure_rtt``, which also tells J-Link the
          address, as the stream would.
        * OpenOCD: ``rtt setup`` and ``rtt start`` (both idempotent), then
          ``rtt channels``, which lists up-channels only once the block is
          found.

        Always 200 with ``found``; a reply never carries exception text. A box
        without this endpoint answers 404, and the CLI then waits as before.
        """
        reply = {'found': False, 'address': None, 'gdbserver_running': False,
                 'backend': None}
        try:
            net = data.get('net') or {}
            channel = data.get('channel', 0)
            if not isinstance(channel, int) or channel < 0:
                self.send_error_response(400, 'channel must be a non-negative integer')
                return
            backend = resolve_backend(net)
            reply['backend'] = backend
            serial, slot, gdb_port, _swo_port, _telnet_port, _rtt_port = _resolve_probe(net)
            search_addr = data.get('search_addr', 0x20000000)
            search_size = data.get('search_size', 0x10000)

            if backend == BACKEND_OPENOCD:
                if not get_openocd_status(serial=serial)['running']:
                    self.send_json_response(200, reply)
                    return
                reply['gdbserver_running'] = True
                _openocd_telnet, tcl_port = _openocd_ports_for_slot(slot)
                rpc = OpenOcdRpc(port=tcl_port, timeout=5.0)
                try:
                    rpc.rtt_setup(search_addr=search_addr, search_size=search_size)
                    rpc.rtt_start()
                    listing = rpc.cmd('rtt channels')
                except OpenOcdRpcError:
                    logger.info('RTT probe: OpenOCD has no control block yet', exc_info=True)
                    listing = ''
                reply['found'] = _rtt_up_channel_listed(listing, channel)
            else:
                if not get_jlink_gdbserver_status(serial=serial)['running']:
                    self.send_json_response(200, reply)
                    return
                reply['gdbserver_running'] = True
                from .api import detect_and_configure_rtt
                rtt_kwargs = {'device_type': _resolve_device_type(net),
                              'serial': serial, 'gdb_port': gdb_port}
                for key in ('search_addr', 'search_size', 'chunk_size'):
                    if key in data:
                        rtt_kwargs[key] = data[key]
                result = detect_and_configure_rtt(**rtt_kwargs)
                reply['found'] = bool(result.get('found'))
                if reply['found']:
                    reply['address'] = str(result.get('address'))
            self.send_json_response(200, reply)
        except Exception:
            logger.exception('RTT probe failed')
            self.send_error_response(500, 'RTT probe failed; see the debug service log')

    def handle_rtt(self, data: Dict[str, Any]):
        """Stream RTT; pause a console capture of the same channel meanwhile.

        The RTT telnet port takes one client. A capture on the box
        (``lager console NET:rtt0``) gives it up for the length of the stream
        and resumes after it, as a UART capture does for ``lager uart``.
        """
        from lager.protocols.uart import console_client
        name = _rtt_console_name(data)
        lease = None
        if name is not None:
            lease = console_client.pause_capture(name, reason='an RTT stream (/debug/rtt)')
        try:
            self._stream_rtt(data)
        finally:
            if lease:
                console_client.resume_capture(name, lease)

    def _stream_rtt(self, data: Dict[str, Any]):
        """Handle RTT streaming — backend-aware setup, identical TCP streaming.

        Both backends expose the same RTT-over-TCP interface (a telnet-ish
        listener on ``rtt_port_base + channel`` that emits the target's RTT
        output as raw bytes), so the streaming loop is identical. The only
        difference is the per-backend setup we do here:

        * J-Link: call ``detect_and_configure_rtt`` which walks RAM and
          issues ``monitor exec SetRTTAddr`` via GDB MI. J-Link starts its
          RTT telnet server automatically once the address is known.
        * OpenOCD: send ``rtt setup``, ``rtt start``, and
          ``rtt server start <port> <channel>`` over TCL/RPC. The server
          binds to the same per-slot RTT port as J-Link, so downstream
          streaming code is unchanged.
        """
        import socket
        import select

        try:
            channel = data.get('channel', 0)
            timeout_seconds = data.get('timeout', None)  # None = stream until connection closes

            net = data.get('net', {})
            device_type = _resolve_device_type(net)
            backend = resolve_backend(net)
            serial, slot, gdb_port, _swo_port, _telnet_port, rtt_port_base = _resolve_probe(net)
            _openocd_telnet, openocd_tcl_port = _openocd_ports_for_slot(slot)
            rtt_port = rtt_port_base + channel

            # Optional RTT search overrides — both backends accept them, but
            # they're applied through different mechanisms.
            search_addr = data.get('search_addr', 0x20000000)
            search_size = data.get('search_size', 0x10000)

            if backend == BACKEND_OPENOCD:
                if not get_openocd_status(serial=serial)['running']:
                    self.send_error_response(400, 'No debugger connection found')
                    return
                try:
                    rpc = OpenOcdRpc(port=openocd_tcl_port, timeout=10.0)
                    # ``rtt setup`` + ``rtt start`` are idempotent in OpenOCD —
                    # safe to call on every /debug/rtt request.
                    rpc.rtt_setup(search_addr=search_addr, search_size=search_size)
                    rpc.rtt_start()
                    # ``rtt server start`` fails with "RTT server already
                    # started" on subsequent calls; bounce it so the next
                    # client connection succeeds.
                    try:
                        rpc.rtt_server_stop(rtt_port)
                    except OpenOcdRpcError:
                        pass
                    rpc.rtt_server_start(rtt_port, channel=channel)
                except OpenOcdRpcError as exc:
                    self.send_error_response(500, f'OpenOCD RTT setup failed: {exc}')
                    return
            else:
                # J-Link path: existing behaviour.
                gdbserver_status = get_jlink_gdbserver_status(serial=serial)
                if not gdbserver_status['running']:
                    self.send_error_response(400, 'No debugger connection found')
                    return

                # AUTO-DETECT RTT CONTROL BLOCK
                from .api import detect_and_configure_rtt

                rtt_kwargs = {
                    'device_type': device_type,
                    'serial': serial,
                    'gdb_port': gdb_port,
                }
                if 'search_addr' in data:
                    rtt_kwargs['search_addr'] = data['search_addr']
                if 'search_size' in data:
                    rtt_kwargs['search_size'] = data['search_size']
                if 'chunk_size' in data:
                    rtt_kwargs['chunk_size'] = data['chunk_size']
                rtt_result = detect_and_configure_rtt(**rtt_kwargs)
                if rtt_result['found']:
                    logger.info(f"RTT auto-detection successful: {rtt_result['address']}")
                elif rtt_result['error']:
                    logger.warning(f"RTT auto-detection failed (continuing anyway): {rtt_result['error']}")

            # Connect to J-Link RTT telnet server with retry logic
            # This is needed because after a device reset, the RTT telnet port may not be
            # immediately available as J-Link needs to re-scan for the RTT control block
            import time

            # For channel 0, retry multiple times (RTT may be initializing)
            # For channel != 0, only try once (channel likely doesn't exist)
            max_retries = 5 if channel == 0 else 1
            retry_delay = 0.5
            rtt_socket = None

            for attempt in range(max_retries):
                try:
                    # Try IPv6 first (::1), then fall back to IPv4 (127.0.0.1)
                    # J-Link may bind to either depending on system configuration
                    rtt_socket = None
                    last_error = None

                    for family, addr in [(socket.AF_INET6, '::1'), (socket.AF_INET, '127.0.0.1')]:
                        try:
                            rtt_socket = socket.socket(family, socket.SOCK_STREAM)
                            rtt_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                            rtt_socket.settimeout(2.0)
                            rtt_socket.connect((addr, rtt_port))
                            logger.info(f"RTT connection established on attempt {attempt + 1} using {addr}:{rtt_port}")
                            break  # Connection successful
                        except (ConnectionRefusedError, socket.timeout, OSError) as e:
                            last_error = e
                            if rtt_socket:
                                try:
                                    rtt_socket.close()
                                except OSError:
                                    pass
                                rtt_socket = None

                    if rtt_socket:
                        break  # Successfully connected
                    else:
                        raise last_error  # Raise the last error to trigger retry logic
                except (ConnectionRefusedError, socket.timeout, OSError) as conn_err:
                    if rtt_socket:
                        try:
                            rtt_socket.close()
                        except OSError:
                            pass
                        rtt_socket = None

                    if attempt < max_retries - 1:
                        logger.warning(f"RTT connection attempt {attempt + 1}/{max_retries} failed: {conn_err}. Retrying in {retry_delay:.1f}s...")
                        time.sleep(retry_delay)
                        retry_delay *= 1.5  # Exponential backoff
                    else:
                        logger.error(f"RTT connection failed after {max_retries} attempts: {conn_err}")
                        # Provide different error messages for channel 0 vs other channels
                        if channel == 0:
                            error_msg = f'Cannot connect to RTT telnet port (localhost:{rtt_port}) after {max_retries} attempts. Device may not have RTT initialized yet.'
                        else:
                            error_msg = f'RTT channel {channel} is not available. The firmware may not have this channel configured. Try channel 0.'
                        self.send_error_response(500, error_msg)
                        return

            if not rtt_socket:
                self.send_error_response(500, 'Failed to establish RTT connection')
                return

            # Set non-blocking for streaming
            rtt_socket.setblocking(False)

            # Send chunked transfer encoding response headers
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()

            # Stream RTT data using chunked encoding
            import time
            start_time = time.time()
            bytes_streamed = 0
            # OpenOCD's ``rtt server`` doesn't emit a banner — it streams raw
            # RTT bytes from the moment a client connects. Only J-Link's
            # RTTTelnetPort prefixes "SEGGER J-Link V... - Real time terminal
            # output\r\n...\r\nProcess: JLinkGDBServerCLExe\r\n", which we
            # strip here so downstream consumers (defmt-print etc.) see clean
            # RTT.
            banner_skipped = (backend == BACKEND_OPENOCD)

            try:
                while True:
                    # Check timeout
                    if timeout_seconds and (time.time() - start_time >= timeout_seconds):
                        break

                    # Use select to wait for data with timeout
                    ready = select.select([rtt_socket], [], [], 0.1)
                    if ready[0]:
                        try:
                            data_chunk = rtt_socket.recv(4096)
                            if not data_chunk:
                                # Connection closed by remote (J-Link)
                                # This can happen if:
                                # 1. J-Link detected no RTT control block in RAM
                                # 2. Device was reset and RTT needs reinitialization
                                # 3. J-Link server is shutting down
                                logger.warning("RTT telnet connection closed by J-Link (no data received)")
                                break

                            # Skip J-Link telnet banner on first chunk
                            # Banner format: "SEGGER J-Link V7.94a - Real time terminal output\r\n..."
                            # We need to skip everything up to and including the banner lines
                            if not banner_skipped:
                                # Look for the end of the banner (typically ends with "Process: JLinkGDBServerCLExe\r\n")
                                # Skip any data that starts with "SEGGER" or contains telnet banner text
                                if data_chunk.startswith(b'SEGGER') or b'terminal output' in data_chunk:
                                    # Find the last newline in the banner section
                                    # Banner typically has 3 lines ending with \r\n
                                    lines = data_chunk.split(b'\r\n')
                                    if len(lines) >= 3:
                                        # Skip first 3 lines (banner), keep the rest
                                        data_chunk = b'\r\n'.join(lines[3:])
                                banner_skipped = True
                                # If the entire chunk was banner, skip it
                                if len(data_chunk) == 0 or data_chunk == b'\r\n':
                                    continue

                            # Send chunk in HTTP chunked transfer encoding format
                            # Format: size in hex + CRLF + data + CRLF
                            chunk_size = hex(len(data_chunk))[2:].encode('ascii')
                            self.wfile.write(chunk_size + b'\r\n')
                            self.wfile.write(data_chunk)
                            self.wfile.write(b'\r\n')
                            self.wfile.flush()

                            bytes_streamed += len(data_chunk)

                        except socket.error as e:
                            logger.error(f"RTT socket error: {e}")
                            break
                    else:
                        # No data available, continue waiting
                        pass

            except (BrokenPipeError, ConnectionResetError) as e:
                # Client disconnected (Ctrl+C)
                logger.info(f"RTT client disconnected: {e}")
            finally:
                # Send final zero-length chunk to end chunked encoding
                try:
                    self.wfile.write(b'0\r\n\r\n')
                    self.wfile.flush()
                except OSError:
                    pass

                # Properly close and cleanup the RTT telnet socket
                # Use shutdown() before close() to ensure graceful TCP teardown
                try:
                    rtt_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # Socket might already be closed

                try:
                    rtt_socket.close()
                except OSError:
                    pass

                logger.info(f"RTT stream ended. Bytes streamed: {bytes_streamed}")

                # Small delay to ensure telnet connection is fully closed on J-Link side
                # This prevents "connection already active" errors on immediate reconnect
                time.sleep(1.0)

        except Exception as e:
            logger.error(f"RTT streaming failed: {e}", exc_info=True)
            # Can't send error response after headers are sent
            pass


class DebugService:
    """Debug service manager."""

    def __init__(self, host=SERVICE_HOST, port=SERVICE_PORT):
        self.host = host
        self.port = port
        self.server = None
        self.running = False

    def start(self):
        """Start the debug service."""
        global start_time
        start_time = time.time()

        logger.info(f"Starting Lager Debug Service v{SERVICE_VERSION}")
        logger.info(f"Listening on {self.host}:{self.port} (accessible via port forwarding)")

        # A box upgrading into per-net scripts can still be carrying the old
        # shared file. Nothing reads it any more, so it would just sit there
        # confusing whoever next goes looking. The service restarts on update,
        # which makes this the upgrade hook.
        purge_legacy_script_file()

        try:
            self.server = ThreadingHTTPServer((self.host, self.port), DebugServiceHandler)
            self.running = True

            # Register signal handlers
            signal.signal(signal.SIGTERM, self._handle_signal)
            signal.signal(signal.SIGINT, self._handle_signal)

            logger.info("Service started successfully")

            # Serve until a signal asks serve_forever() to return.
            self.server.serve_forever()

        except Exception as e:
            logger.error(f"Failed to start service: {e}", exc_info=True)
            sys.exit(1)

        self.server.server_close()
        logger.info("Service stopped")

    def stop(self):
        """Stop the debug service."""
        logger.info("Stopping Lager Debug Service")
        self.running = False

        if self.server:
            self.server.shutdown()
            self.server.server_close()

        logger.info("Service stopped")

    def _handle_signal(self, signum, frame):
        """Handle shutdown signals.

        The handler runs in the main thread, which is the thread inside
        serve_forever(). shutdown() waits for serve_forever() to return, so
        calling it here waited on itself forever: the service never exited on
        SIGTERM, and every container stop sat out Docker's 10-second timeout
        before the SIGKILL (measured: 11 s of each box update). It is asked
        from another thread instead; serve_forever() then returns to start(),
        which closes the server.
        """
        logger.info(f"Received signal {signum}, shutting down")
        self.running = False
        if self.server:
            threading.Thread(target=self.server.shutdown, daemon=True).start()


def main():
    """Main entry point."""
    service = DebugService()
    service.start()


if __name__ == '__main__':
    main()
