#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Lager Box HTTP+WebSocket Server

Standalone Flask+SocketIO server for the Python container that provides direct access
to hardware control functions without requiring the controller container.

This server runs independently and handles multiple hardware subsystems:
- UART: Serial communication (read-only HTTP streaming and interactive WebSocket)
- Supply: Power supply monitoring and control (WebSocket with real-time updates)
- Additional hardware services can be added here

Supports both HTTP and WebSocket for bidirectional communication.
"""
import sys
import os
import logging
import threading
import signal
from flask import Flask, request, jsonify
from flask_socketio import SocketIO, emit, disconnect

# Add box_python to path
sys.path.insert(0, '/app/box_python')

# Pre-import modules that might have issues in threading context
# This fixes "No module named 'usb.util'" errors in Flask-SocketIO threads
try:
    # CRITICAL: Import parent package first, then submodules using 'from import'
    # Direct 'import usb.util' can fail in Flask-SocketIO threading context
    import usb
    from usb import util, core

    import pyvisa

    # Ensure these modules are in sys.modules so threads can find them
    sys.modules['usb'] = usb
    sys.modules['usb.util'] = util
    sys.modules['usb.core'] = core

    # Try to check if pyvisa can see USB
    try:
        import pyvisa_py
    except ImportError:
        pass

except ImportError as e:
    import traceback
    logging.getLogger(__name__).error("Could not pre-import USB modules: %s\n%s", e, traceback.format_exc())

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

#: GET /status's policy error when the policy cannot be read at all. A literal,
#: not imported: it must hold even when lager.policy itself fails to import.
#: Equal to lager.policy.UNREADABLE_ERROR (test_status_policy_error.py).
_POLICY_UNREADABLE = 'policy could not be read; see the box log'

SECRET_KEY_PATH = '/etc/lager/secret_key'


def _load_secret_key():
    """Resolve Flask SECRET_KEY: env var, then persistent file, else generate and persist.

    /etc/lager is host-mounted (see start_box.sh), so a key written there
    survives container rebuilds/restarts and Flask sessions stay valid.
    """
    key = os.environ.get('SECRET_KEY')
    if key:
        return key

    try:
        with open(SECRET_KEY_PATH) as f:
            key = f.read().strip()
    except FileNotFoundError:
        key = None
    except OSError as e:
        logger.warning("Could not read %s: %s", SECRET_KEY_PATH, e)
        key = None

    if key:
        try:
            os.chmod(SECRET_KEY_PATH, 0o600)
        except OSError:
            pass
        return key

    key = os.urandom(24).hex()
    try:
        fd = os.open(SECRET_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(key)
    except OSError as e:
        logger.warning(
            "Could not persist SECRET_KEY to %s; sessions will not survive restart: %s",
            SECRET_KEY_PATH, e
        )
    return key


# Create Flask app
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB max request size
app.config['SECRET_KEY'] = _load_secret_key()

# Initialize SocketIO
# Force threading mode since eventlet 0.35.2 has issues with Python 3.12
socketio = SocketIO(
    app,
    cors_allowed_origins="*",  # Allow all origins for now (can restrict later)
    async_mode='threading',  # Force threading mode (eventlet has Python 3.12 compatibility issues)
    logger=False,
    engineio_logger=False,
    ping_timeout=60,
    ping_interval=25
)

# Import UART handlers from modular http package
from lager.http_handlers.uart import (
    active_uart_sessions,
    active_uart_sessions_lock,
    register_uart_routes,
    register_uart_socketio,
    cleanup_uart_sessions,
)

# Import RTT handlers from modular http package (bi-directional RTT over
# the /rtt WebSocket namespace, used by `lager debug <net> gdbserver --rtt
# --interactive`)
from lager.http_handlers.rtt import (
    register_rtt_socketio,
    cleanup_rtt_sessions,
)

# Import supply handlers from modular http package
from lager.http_handlers.supply import (
    register_supply_routes,
    register_supply_socketio,
    cleanup_supply_sessions,
)
# Import battery handlers from modular http package (mirrors supply migration)
from lager.http_handlers.battery import (
    register_battery_routes,
    register_battery_socketio,
    cleanup_battery_sessions,
)
# Import USB handler (fast-path mirror of supply/battery; no SocketIO).
from lager.http_handlers.usb import register_usb_routes

# Import generic net command handler (warm-path replacement for the
# `lager python` exec path on instruments without a dedicated endpoint).
try:
    from lager.http_handlers.net_command import register_net_command_routes, ROLE_ACTIONS
    _has_net_command = True
    _net_command_roles = sorted(ROLE_ACTIONS.keys())
except Exception as e:
    logger.warning("Net command handler not available: %s", e)
    _has_net_command = False
    _net_command_roles = []

# Import scope handler (ticket + WebSocket relay to the oscilloscope daemon).
# Optional because the relay needs simple_websocket, and a box image without
# it should still serve every other net rather than failing to start.
try:
    from lager.http_handlers.scope import register_scope_routes, register_scope_socketio
    _has_scope = True
except Exception as e:
    logger.warning("Scope handler not available: %s", e)
    _has_scope = False

# Import box-level BLE handler (bleak on a dedicated event-loop thread).
try:
    from lager.http_handlers.ble import register_ble_routes
    _has_ble = True
except Exception as e:
    logger.warning("BLE handler not available: %s", e)
    _has_ble = False

# Import box-level WiFi handler (nmcli/iwlist wrappers in lager.protocols.wifi).
try:
    from lager.http_handlers.wifi import register_wifi_routes
    _has_wifi = True
except Exception as e:
    logger.warning("WiFi handler not available: %s", e)
    _has_wifi = False

# Import box-level BluFi handler (ESP32 WiFi provisioning over BLE).
try:
    from lager.http_handlers.blufi import register_blufi_routes
    _has_blufi = True
except Exception as e:
    logger.warning("BluFi handler not available: %s", e)
    _has_blufi = False

# Import nets handler
try:
    from lager.http_handlers.nets_handler import register_nets_routes
    _has_nets = True
except Exception as e:
    logger.warning("Nets handlers not available: %s", e)
    _has_nets = False

# Import per-net metadata handler (purpose/notes/tags sync with the control plane)
try:
    from lager.http_handlers.net_metadata_handler import register_net_metadata_routes
    _has_net_metadata = True
except Exception as e:
    logger.warning("Net metadata handlers not available: %s", e)
    _has_net_metadata = False

# Import box-level metadata handler (the box's own description)
try:
    from lager.http_handlers.box_metadata_handler import (
        register_box_metadata_routes,
        _read_box_metadata,
    )
    _has_box_metadata = True
except Exception as e:
    logger.warning("Box metadata handlers not available: %s", e)
    _has_box_metadata = False

# Import instruments handler
try:
    from lager.http_handlers.instruments_handler import register_instruments_routes
    _has_instruments = True
except Exception as e:
    logger.warning("Instruments handlers not available: %s", e)
    _has_instruments = False

# Import bench-manifest handler (GET /bench: the whole bench as one document)
try:
    from lager.http_handlers.bench_manifest_handler import register_bench_manifest_routes
    _has_bench_manifest = True
except Exception as e:
    logger.warning("Bench manifest handler not available: %s", e)
    _has_bench_manifest = False

# Import safe-state handler (PUT /nets/<name>/safe-state, POST /bench/safe)
try:
    from lager.http_handlers.safe_state_handler import register_safe_state_routes
    _has_safe_state = True
except Exception as e:
    logger.warning("Safe-state handler not available: %s", e)
    _has_safe_state = False

# Import custom-devices handler (`lager nets assign` backend)
try:
    from lager.http_handlers.custom_devices_handler import register_custom_devices_routes
    _has_custom_devices = True
except Exception as e:
    logger.warning("Custom-devices handlers not available: %s", e)
    _has_custom_devices = False

# Import custom-drivers handler (`lager drivers`, custom nets)
try:
    from lager.http_handlers.drivers_handler import register_drivers_routes
    from lager.drivers import registry as _driver_registry
    _has_drivers = True
except Exception as e:
    logger.warning("Custom-drivers handlers not available: %s", e)
    _has_drivers = False


def _net_command_roles_now():
    """Built-in /net/command roles plus the custom drivers installed right now.

    _net_command_roles is fixed at import; drivers come and go at runtime.
    """
    if not (_has_net_command and _has_drivers):
        return _net_command_roles
    try:
        custom = [d['type'] for d in _driver_registry.list_drivers() if d.get('status') == 'ok']
    except Exception:
        custom = []
    return sorted(set(_net_command_roles) | set(custom))


# Import binaries + download-file handler
try:
    from lager.http_handlers.binaries_handler import register_binaries_routes
    _has_binaries = True
except Exception as e:
    logger.warning("Binaries handlers not available: %s", e)
    _has_binaries = False

# Import lock handler
try:
    from lager.http_handlers.lock_handler import register_lock_routes
    _has_lock = True
except Exception as e:
    logger.warning("Lock handlers not available: %s", e)
    _has_lock = False

# Import diagnose handler (0.20.0+)
try:
    from lager.http_handlers.diagnose import register_diagnose_routes
    _has_diagnose = True
except Exception as e:
    logger.warning("Diagnose handlers not available: %s", e)
    _has_diagnose = False

# Global dictionary to track active supply monitoring sessions
# Format: {session_id: {'netname': str, 'stop_event': event_obj, 'thread': thread_obj, 'instrument_lock': Lock}}
active_supply_sessions = {}
active_supply_sessions_lock = threading.Lock()

# Global dictionary to track active battery monitoring sessions
# Format: {session_id: {'netname': str, 'stop_event': event_obj, 'thread': thread_obj, 'instrument_lock': Lock}}
active_battery_sessions = {}
active_battery_sessions_lock = threading.Lock()

# Global dictionary to track instrument locks (one lock per netname to prevent concurrent SCPI queries)
# Format: {netname: threading.Lock()}
instrument_locks = {}
instrument_locks_lock = threading.Lock()


# Health check endpoint
@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint."""
    return jsonify({
        'status': 'healthy',
        'service': 'lager-python-box',
        'version': '1.0.0',
        'websocket': 'enabled'
    })


@app.route('/hello', methods=['GET'])
def hello():
    """Basic connectivity test."""
    return jsonify({
        'message': 'Hello from Lager Python Box!',
        'service': 'lager-python-box',
        'websocket': 'enabled'
    })


@app.route('/policy', methods=['GET'])
def policy_view():
    """The bench policy in force: its summary plus the signed document.

    Read-only by design. The policy is installed over SSH into a directory
    the container mounts read-only (see lager.policy), never over HTTP.
    """
    from lager import policy as _policy
    return jsonify(_policy.public_view())


@app.route('/status', methods=['GET'])
def status():
    """Return box status for control plane probing."""
    import json as _json
    from lager.nets.constants import NetType
    from lager.constants import REF_FILE_PATH

    version = 'unknown'
    try:
        with open('/etc/lager/version', 'r') as f:
            version_content = f.read().strip()
            version = version_content.split('|', 1)[0] if '|' in version_content else version_content
    except (FileNotFoundError, IOError):
        pass

    # Which ref produced this code, as `<ref>@<sha>`. Absent (None) on a box
    # that has not been updated since this file was introduced, and on any box
    # where the best-effort write failed -- callers must treat it as optional
    # rather than assuming a value. The version number alone cannot answer
    # this: a branch not yet bumped past the last release serializes to the
    # same string as the release tag.
    ref = None
    try:
        with open(REF_FILE_PATH, 'r') as f:
            ref = f.read().strip() or None
    except (FileNotFoundError, IOError):
        pass

    nets = []
    try:
        with open('/etc/lager/saved_nets.json', 'r') as f:
            saved_nets = _json.load(f)
        for net in saved_nets:
            if not isinstance(net, dict):
                continue
            role = net.get('role', '')
            try:
                net_type = NetType.from_role(role).name
            except (KeyError, ValueError):
                net_type = role
            # Metadata rides along so the control plane can reconcile it from
            # the same probe that discovers the net, rather than issuing one
            # extra round trip per net. Keys are always present (empty when
            # unset) so a caller can tell "this box reports metadata and the
            # field is empty" from "this box predates the feature", which is
            # the distinction last-write-wins reconciliation turns on.
            try:
                nets.append({
                    'name': net.get('name', ''),
                    'type': net_type,
                    'purpose': net.get('purpose') or '',
                    'notes': net.get('notes') or '',
                    'tags': list(net.get('tags') or []),
                    'dut_connection': net.get('dut_connection') or '',
                    'test_hints': list(net.get('test_hints') or []),
                    'metadata_timestamps': net.get('metadata_timestamps') or {},
                })
            except TypeError:
                # One record with a non-iterable `tags` or `test_hints` is
                # skipped; the rest of the list still rides along.
                continue
    # ValueError covers JSONDecodeError and UnicodeDecodeError; OSError an
    # unreadable file. TypeError: a top-level value that is not iterable.
    except (OSError, ValueError, TypeError):
        pass

    # Box-level description, read from its own file. None on a box that has
    # never been described and on one whose handler failed to import.
    box_description = None
    if _has_box_metadata:
        try:
            box_description = _read_box_metadata().get('description')
        except Exception as e:  # never let metadata break the health probe
            logger.warning("Could not read box metadata: %s", e)

    # The bench policy's mode and hash, so a client learns what it may do in
    # the same read that finds the box. Never let it break the probe.
    try:
        from lager import policy as _policy
        policy_summary = _policy.summary()
    except Exception:  # noqa: BLE001 -- the health probe must answer
        # The exception goes to the log only: a reply must not carry it.
        logger.warning("Could not read the bench policy", exc_info=True)
        policy_summary = {'state': 'invalid', 'mode': 'supervised',
                          'error': _POLICY_UNREADABLE}

    return jsonify({
        'healthy': True,
        'version': version,
        # Bench policy: {state, mode, hash, serial, issued_at, expires_at,
        # source, issuer, error}. state 'none' is a box with no policy set.
        'policy': policy_summary,
        # `<ref>@<sha>`, or null on a box predating /etc/lager/ref. Clients
        # must tolerate null rather than assuming a value.
        'ref': ref,
        'nets': nets,
        # The box's own description, synced with the control plane. Null on a
        # box that has none; absent entirely on one predating the feature.
        'box_description': box_description,
        # Capabilities let the control plane route per box. `netCommand` means
        # this box serves POST /net/command, so the control plane can use the warm
        # in-process path instead of the `lager python` exec fallback for Tier-1
        # instruments.
        # Must reflect whether the route actually registered (see _has_net_command
        # above): advertising it unconditionally makes the control plane route to
        # /net/command on boxes where the handler import failed, which 404s.
        'capabilities': {
            'netCommand': _has_net_command,
            # Roles served by POST /net/command on this box. Lets clients
            # detect that arm/webcam/router landed (netCommand alone predates
            # them) without version sniffing.
            'netCommandRoles': _net_command_roles_now(),
            # Box-level (non-net) command endpoints.
            'bleCommand': _has_ble,
            'wifiCommand': _has_wifi,
            'blufiCommand': _has_blufi,
            # Actions added to those endpoints later. The endpoint flags above
            # cannot show them, so a client checks these before sending one.
            'wifiDisconnect': _has_wifi,
            'bleGatt': _has_ble,
            'bleSession': _has_ble,
            'blufiDeviceMode': _has_blufi,
            'blufiCustomData': _has_blufi,
            # /custom-devices/* (the `lager nets assign` backend) is served
            # on :9000; lets the CLI/TUI detect boxes that predate it.
            'customDevices': _has_custom_devices,
            # GET|PUT|DELETE /drivers[/<type>] is served on :9000, and
            # /net/command dispatches nets whose role is an installed custom
            # driver. The CLI builds `lager <type>` from GET /drivers and the
            # control plane gates driver pushes on this. A box predating it
            # omits the key, which reads as false.
            'customDrivers': _has_drivers,
            # Driver bundles may declare Python packages ("requirements" in
            # lager_driver.json) and POST /drivers/<type>/deps exists. An
            # older box rejects such a bundle, so the CLI and the control
            # plane check this first to say why.
            'customDriverDeps': _has_drivers,
            # /binaries/* + /download-file are served on :9000 (same wire
            # contracts as the :5000 python-exec service); lets the CLI
            # detect boxes that predate them.
            'binaries': _has_binaries,
            # POST :5000/python accepts runner=pytest (`lager python
            # --pytest`), which runs pytest with lager.testing loaded and
            # records per-test results. An older box would ignore the field
            # and execute main.py, so the CLI refuses unless this is true.
            'pythonPytest': True,
            # GET :5000/run-records lists the box's final run records
            # (`lager runs list`). An older box answers it with 404.
            'runRecordsList': True,
            # PUT /nets/<name>/safety-limits is served on :9000. The control
            # plane must not report a ceiling as enforced on a box that cannot
            # store one, and a version number cannot answer that: an import
            # failure here leaves the route unregistered on a box whose version
            # says it should be there. A box predating the route omits the key
            # entirely, which reads as false.
            'safetyLimits': _has_nets,
            # PUT /nets/<name>/power-up and POST /nets/power-up are served on
            # :9000: a LabJack gpio net's declared power-up level, and the
            # check/write of each LabJack's boot config from those levels.
            'netPowerUp': _has_nets,
            # GET|PUT /nets/<name>/metadata and GET|PUT /box-metadata are
            # served on :9000. The control plane gates its metadata pushes on
            # these: without them it would PUT to a route that 404s on every
            # box that predates the feature, and report a description as synced
            # when nothing was written. A box predating the routes omits the
            # keys entirely, which reads as false.
            'netMetadataSync': _has_net_metadata,
            'boxMetadataSync': _has_box_metadata,
            # GET /bench (the bench manifest) is served on :9000. A client
            # that stores a copy of the bench gates its fetch on this so a
            # box predating the route is read as "older box", not as "no
            # bench". Absent entirely on such a box, which reads as false.
            'benchManifest': _has_bench_manifest,
            # PUT /nets/<name>/safe-state and GET|POST /bench/safe are served
            # on :9000: a net's declared safe state, restored after every
            # `lager python` job and by `lager bench safe`. A box predating
            # them omits the key, which reads as false.
            'benchSafeState': _has_safe_state,
            # GET /nets/state entries carry a structured ``enabled`` for roles
            # with an on/off output, present only when it was read. With this
            # set, a missing ``enabled`` means "not known"; a box predating it
            # omits the key, and a client falls back to the ``state`` text.
            'netsStateEnabled': _has_nets,
            # GET /nets/state?stream=1 answers application/x-ndjson, one line
            # per instrument as it answers and a final {"type": "done"} line
            # (format in nets_handler.nets_state). A client asks for the
            # stream only when this is set; an older box ignores the query
            # parameter and answers with the plain array.
            'netsStateStream': _has_nets,
            # Actions added to a role or route that already existed, which
            # netCommandRoles and the route flags cannot show. A box predating
            # one omits the key, which reads as false.
            'eloadInputSwitch': _has_net_command,
            'batteryEsr': True,
            'supplyProtectionOff': True,
            # /console on :9000: multi-reader console capture with cursors
            # (`lager console`, UARTNet.console). Absent on an older box.
            'console': True,
        },
    })


# Register UART HTTP and WebSocket handlers from modular http package.
# These provide /uart/nets/list (consumed by `lager uart`, `lager nets`, etc.)
# and the /uart WebSocket namespace used by interactive/read-only sessions.
register_uart_routes(app)
register_uart_socketio(socketio)

# Register RTT WebSocket handlers (/rtt namespace, bi-directional RTT for
# interactive defmt-rtt sessions)
register_rtt_socketio(socketio)

# Console capture (/console): multi-reader, cursor-addressed console history
# for uart nets. Captures are opt-in; the ones saved with "console": true
# start here. A failure to start one never stops the server.
from lager.http_handlers.console import register_console_routes
from lager.console import registry as console_registry
register_console_routes(app)

# Register supply HTTP and WebSocket handlers from modular http package
register_supply_routes(app)
register_supply_socketio(socketio)

# Register battery HTTP and WebSocket handlers from modular http package
register_battery_routes(app)
register_battery_socketio(socketio)

# Register USB HTTP handler (fast-path /usb/command; no WebSocket namespace)
register_usb_routes(app)

# The ID net: GET /id and PUT /id read and write this Box's bench and DUT UIDs.
from lager.http_handlers.id_handler import register_id_routes
register_id_routes(app)

# Register generic /net/command handler (if available)
if _has_net_command:
    register_net_command_routes(app)
    logger.info("Net command endpoint registered")
    print("[INIT] Net command endpoint registered", flush=True)
else:
    print("[INIT] Net command endpoint NOT available", flush=True)

# Register box-level BLE handler (if available)
if _has_ble:
    register_ble_routes(app)
    logger.info("BLE endpoint registered")
    print("[INIT] BLE endpoint registered", flush=True)
else:
    print("[INIT] BLE endpoint NOT available", flush=True)

# Register box-level WiFi handler (if available)
if _has_wifi:
    register_wifi_routes(app)
    logger.info("WiFi endpoint registered")
    print("[INIT] WiFi endpoint registered", flush=True)
else:
    print("[INIT] WiFi endpoint NOT available", flush=True)

# Register box-level BluFi handler (if available)
if _has_blufi:
    register_blufi_routes(app)
    logger.info("BluFi endpoint registered")
    print("[INIT] BluFi endpoint registered", flush=True)
else:
    print("[INIT] BluFi endpoint NOT available", flush=True)

# Register nets REST handlers (if available)
if _has_nets:
    register_nets_routes(app)
    logger.info("Nets REST endpoints registered")
    print("[INIT] Nets REST endpoints registered", flush=True)
else:
    print("[INIT] Nets REST endpoints NOT available", flush=True)

# Register per-net metadata REST handlers (if available)
if _has_net_metadata:
    register_net_metadata_routes(app)
    logger.info("Net metadata REST endpoints registered")
    print("[INIT] Net metadata REST endpoints registered", flush=True)
else:
    print("[INIT] Net metadata REST endpoints NOT available", flush=True)

# Register box-metadata REST handlers (if available)
if _has_box_metadata:
    register_box_metadata_routes(app)
    logger.info("Box metadata REST endpoints registered")
    print("[INIT] Box metadata REST endpoints registered", flush=True)
else:
    print("[INIT] Box metadata REST endpoints NOT available", flush=True)

# Register instruments REST handlers (if available)
if _has_instruments:
    register_instruments_routes(app)
    logger.info("Instruments REST endpoints registered")
    print("[INIT] Instruments REST endpoints registered", flush=True)
else:
    print("[INIT] Instruments REST endpoints NOT available", flush=True)

# Register bench-manifest REST handler (if available)
if _has_bench_manifest:
    register_bench_manifest_routes(app)
    logger.info("Bench manifest REST endpoint registered")
    print("[INIT] Bench manifest REST endpoint registered", flush=True)
else:
    print("[INIT] Bench manifest REST endpoint NOT available", flush=True)

# Register safe-state REST handlers (if available)
if _has_safe_state:
    register_safe_state_routes(app)
    logger.info("Safe-state REST endpoints registered")
    print("[INIT] Safe-state REST endpoints registered", flush=True)
else:
    print("[INIT] Safe-state REST endpoints NOT available", flush=True)

# Register custom-drivers REST handlers (if available)
if _has_drivers:
    register_drivers_routes(app)
    logger.info("Custom-drivers REST endpoints registered (/drivers/*)")
    # Start the drivers' forkserver off the request path, so the first
    # custom-net command does not wait for lager to import.
    if _driver_registry.list_drivers():
        from lager.drivers import runner as _driver_runner
        threading.Thread(target=_driver_runner.warm, name='drivers-warm', daemon=True).start()
    print("[INIT] Custom-drivers REST endpoints registered", flush=True)
else:
    print("[INIT] Custom-drivers REST endpoints NOT available", flush=True)

# Register custom-devices REST handlers (if available)
if _has_custom_devices:
    register_custom_devices_routes(app)
    logger.info("Custom-devices REST endpoints registered (/custom-devices/*)")
    print("[INIT] Custom-devices REST endpoints registered", flush=True)
else:
    print("[INIT] Custom-devices REST endpoints NOT available", flush=True)

# Register binaries + download-file REST handlers (if available)
if _has_binaries:
    register_binaries_routes(app)
    logger.info("Binaries REST endpoints registered (/binaries/*, /download-file)")
    print("[INIT] Binaries REST endpoints registered", flush=True)
else:
    print("[INIT] Binaries REST endpoints NOT available", flush=True)

# Register lock REST handlers (if available)
if _has_lock:
    register_lock_routes(app)
    logger.info("Lock REST endpoints registered")
    print("[INIT] Lock REST endpoints registered", flush=True)
else:
    print("[INIT] Lock REST endpoints NOT available", flush=True)

# Register scope REST + WebSocket relay handlers
if _has_scope:
    register_scope_routes(app)
    register_scope_socketio(socketio)
    logger.info("Scope endpoints registered (/scope/<net>/stream, /scope/<net>/ws)")
    print("[INIT] Scope endpoints registered", flush=True)
else:
    print("[INIT] Scope endpoints NOT available", flush=True)

# Register diagnose REST handlers (0.20.0+)
if _has_diagnose:
    register_diagnose_routes(app)
    logger.info("Diagnose REST endpoints registered (/diagnose/usb, /diagnose/visa)")
    print("[INIT] Diagnose REST endpoints registered", flush=True)
else:
    print("[INIT] Diagnose REST endpoints NOT available", flush=True)


# Supply HTTP endpoint (handled by supply.py module, this is now commented out)
# @app.route('/supply/command', methods=['POST'])
def _supply_command_http_disabled():
    """
    Execute a supply command using an active WebSocket session's supply driver.

    This allows CLI commands from other terminals to work while the TUI is running,
    by reusing the WebSocket session's USB connection instead of trying to open a new one.

    Request body:
    {
        "netname": "supply1",
        "action": "voltage" | "current" | "enable" | "disable" | "ocp" | "ovp",
        "params": {"value": 3.3}  # Optional, for set operations
    }

    Returns:
    {
        "success": true,
        "action": "voltage",
        "message": "Voltage set to 3.3V"
    }
    """
    try:
        data = request.get_json()
        netname = data.get('netname')
        action = data.get('action')
        params = data.get('params', {})

        if not netname or not action:
            return jsonify({'success': False, 'error': 'netname and action are required'}), 400

        # Find an active WebSocket session for this netname and get instrument lock
        session_id = None
        supply = None
        channel = None
        voltage_max = 0
        current_max = 0
        instr_lock = None

        with active_supply_sessions_lock:
            for sid, session_info in active_supply_sessions.items():
                if session_info.get('netname') == netname:
                    session_id = sid
                    supply = session_info.get('supply')
                    channel = session_info.get('channel')
                    voltage_max = session_info.get('voltage_max', 0)
                    current_max = session_info.get('current_max', 0)
                    instr_lock = session_info.get('instrument_lock')
                    break

        if not supply:
            return jsonify({
                'success': False,
                'error': f'No active WebSocket session found for {netname}. Start the TUI first with: lager supply {netname} tui'
            }), 404

        # CRITICAL: Lock instrument access to prevent concurrent queries
        if instr_lock:
            instr_lock.acquire()

        # Execute the command using the same logic as WebSocket commands
        result = {'success': True, 'action': action}
        value = params.get('value')

        try:
            if action == 'voltage':
                if value is not None and voltage_max > 0 and value > voltage_max:
                    return jsonify({'success': False, 'error': f'Voltage {value}V exceeds hardware limit {voltage_max}V'}), 400
                if value is not None:
                    supply.voltage(value=value)
                    result['message'] = f'Voltage set to {value}V'
                else:
                    v_set = float(supply.get_channel_voltage(source=channel))
                    result['message'] = f'Voltage setpoint: {v_set}V'

            elif action == 'current':
                if value is not None and current_max > 0 and value > current_max:
                    return jsonify({'success': False, 'error': f'Current {value}A exceeds hardware limit {current_max}A'}), 400
                if value is not None:
                    supply.current(value=value)
                    result['message'] = f'Current limit set to {value}A'
                else:
                    i_set = float(supply.get_channel_current(source=channel))
                    result['message'] = f'Current setpoint: {i_set}A'

            elif action == 'enable':
                supply.enable()
                result['message'] = 'Supply output enabled'

            elif action == 'disable':
                supply.disable()
                result['message'] = 'Supply output disabled'

            elif action == 'ocp':
                if value is not None and current_max > 0 and value > current_max:
                    return jsonify({'success': False, 'error': f'OCP {value}A exceeds hardware current limit {current_max}A'}), 400
                if value is not None:
                    supply.set_overcurrent_protection_value(value, channel=channel)
                    supply.enable_overcurrent_protection(channel=channel)
                    result['message'] = f'OCP limit set to {value}A'
                else:
                    ocp = supply.get_overcurrent_protection_value(channel)
                    result['message'] = f'OCP limit: {ocp}A'

            elif action == 'ovp':
                if value is not None and voltage_max > 0 and value > voltage_max:
                    return jsonify({'success': False, 'error': f'OVP {value}V exceeds hardware voltage limit {voltage_max}V'}), 400
                if value is not None:
                    supply.set_overvoltage_protection_value(value, channel=channel)
                    supply.enable_overvoltage_protection(channel=channel)
                    result['message'] = f'OVP limit set to {value}V'
                else:
                    ovp = supply.get_overvoltage_protection_value(channel)
                    result['message'] = f'OVP limit: {ovp}V'

            elif action == 'state':
                # Get current state from the supply
                # None = the supply did not say; never reported as OFF.
                enabled = supply.output_state(channel=channel)
                voltage_set = float(supply.get_channel_voltage(source=channel))
                current_set = float(supply.get_channel_current(source=channel))

                # Try to get measurements if output is on
                try:
                    if enabled:
                        voltage_meas = float(supply.measure_voltage())
                        current_meas = float(supply.measure_current())
                    elif enabled is None:
                        voltage_meas = current_meas = "n/a"
                    else:
                        voltage_meas = 0.0
                        current_meas = 0.0
                except Exception:
                    voltage_meas = current_meas = "n/a"

                state_str = {True: "ON", False: "OFF"}.get(enabled, "UNKNOWN")
                result['message'] = f'Channel {channel}: {state_str}, Set: {voltage_set}V/{current_set}A, Measured: {voltage_meas}V/{current_meas}A'

            else:
                return jsonify({'success': False, 'error': f'Unknown action: {action}'}), 400

            logger.info(f"[HTTP] Supply command executed: {action} on {netname} (session {session_id})")
            return jsonify(result)
        finally:
            # CRITICAL: Always release instrument lock
            if instr_lock and instr_lock.locked():
                instr_lock.release()

    except Exception as e:
        logger.exception(f"[HTTP] Error executing supply command")
        return jsonify({'success': False, 'error': str(e)}), 500


# Error handlers
@app.errorhandler(404)
def not_found(e):
    """Handle 404 errors."""
    return jsonify({
        'error': 'Not found',
        'message': 'The requested endpoint does not exist'
    }), 404


@app.errorhandler(500)
def internal_error(e):
    """Handle 500 errors."""
    logger.exception("Internal server error")
    return jsonify({
        'error': 'Internal server error',
        'message': str(e)
    }), 500


def signal_handler(signum, frame):
    """Handle termination signals gracefully."""
    sig_name = signal.Signals(signum).name
    logger.info(f"Received signal {sig_name}, shutting down gracefully...")
    # Cleanup any active UART sessions (using modular cleanup function)
    cleanup_uart_sessions()
    # Stop console captures (closes their ports)
    console_registry.stop_all()
    # Cleanup any active RTT sessions (releases RTT telnet connections)
    cleanup_rtt_sessions()
    # Cleanup any active supply sessions (using modular cleanup function)
    cleanup_supply_sessions()
    cleanup_battery_sessions()
    # Cleanup any active battery sessions
    with active_battery_sessions_lock:
        for session_id, session in list(active_battery_sessions.items()):
            try:
                if 'stop_event' in session:
                    session['stop_event'].set()
            except Exception as e:
                logger.error(f"Error cleaning up battery session {session_id}: {e}")
        active_battery_sessions.clear()
    logger.info("Cleanup complete, exiting")
    sys.exit(0)


def main():
    """
    Start the Flask + SocketIO server in standalone mode.

    Note: This is only used when running the script directly (e.g., for testing).
    In production, the app is run via Gunicorn with gevent workers.
    See: start-services.sh
    """
    # Ignore SIGPIPE to prevent server crash when client disconnects during streaming
    # SIGPIPE occurs when writing to a closed socket (e.g., HTTP streaming when client presses Ctrl+C)
    # By ignoring it, we let the Python exception handling (BrokenPipeError) deal with it gracefully
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Get port from environment or use default
    port = int(os.environ.get('LAGER_HTTP_PORT', 9000))
    host = os.environ.get('LAGER_HTTP_HOST', '0.0.0.0')

    logger.info(f"Starting Lager Python Box HTTP+WebSocket server on {host}:{port}")
    logger.info("Available endpoints:")
    logger.info("  GET  /health - Health check")
    logger.info("  GET  /hello - Connectivity test")
    logger.info("  GET  /uart/nets/list - List all saved nets")
    logger.info("  POST /uart/net/stream - UART streaming (HTTP, read-only)")
    logger.info("  POST /supply/command - Supply command (HTTP, reuses TUI session)")
    logger.info("  POST /battery/command - Battery command (HTTP, reuses TUI session)")
    logger.info("  WS   /uart - Interactive UART (WebSocket, bidirectional)")
    logger.info("  WS   /supply - Supply monitoring and control (WebSocket, bidirectional)")
    logger.info("  WS   /battery - Battery monitoring and control (WebSocket, bidirectional)")
    logger.info("  GET  /console/<net> - Console capture: read lines by cursor")

    # Persistent console captures (saved nets with "console": true).
    started = console_registry.autostart()
    if started:
        logger.info("Console capture started for: %s", ", ".join(started))

    try:
        # Run SocketIO server (handles both HTTP and WebSocket)
        # Note: socketio.run() automatically uses threaded mode for better connection handling
        socketio.run(
            app,
            host=host,
            port=port,
            debug=False,
            use_reloader=False,
            allow_unsafe_werkzeug=True  # OK for low-traffic box use; consider Gunicorn for high-traffic deployments
        )
    except KeyboardInterrupt:
        logger.info("Server interrupted by user")
        signal_handler(signal.SIGINT, None)
    except Exception as e:
        logger.exception(f"Server crashed with error: {e}")
        sys.exit(1)


if __name__ == '__main__':
    main()
