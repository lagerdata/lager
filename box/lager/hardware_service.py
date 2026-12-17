#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Lager Hardware Invocation Service

Provides HTTP endpoint for invoking hardware control functions via the Device proxy pattern.
This service runs on port 8080 and handles dynamic method invocation on hardware modules.

The Device proxy (pcb/device.py) sends POST requests to /invoke with:
- device: module name (e.g., 'rigol_dp800', 'keithley', 'labjack')
- function: method name to call
- args/kwargs: function arguments
- net_info: network/channel configuration

This service imports the appropriate module, instantiates the device, and calls the method.
"""

import sys
import os
import json
import logging
import importlib
import threading
import time
import traceback
import atexit
from flask import Flask, request, jsonify

from lager import policy, safety
from lager.util import self_restart as _self_restart
from lager.util.self_restart import restarting_message, usb_ids_from_address
from lager.util.watchdog import run_with_deadline

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Create Flask app
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024  # 10MB max request size

# Service configuration
SERVICE_HOST = '0.0.0.0'  # Listen on all interfaces for multi-VPN support
SERVICE_PORT = 8080
SERVICE_VERSION = '1.0.0'

# Cache for instantiated devices to avoid repeated initialization
# Format: {(device_name, net_info_hash): device_instance}
device_cache = {}

# Cache for modules used to create devices (for retry on stale sessions)
# Format: {(device_name, net_info_hash): module}
module_cache = {}

# Per-device locks for serializing concurrent /invoke calls to the same
# cached driver. Flask runs threaded=True, so without this two requests
# (e.g. WS monitor tick + TUI command) racing on the same VISA session
# produce "Query INTERRUPTED" pyvisa errors. Lock is acquired per call;
# never held across calls.
#
# When the request has a VISA address, we lock on the address itself so
# that two driver classes wrapping the same physical USB device (e.g.
# Keithley 2281S supply + battery) serialize their SCPI calls. Locking
# on cache_key alone would let them race on the USB bus.
device_locks = {}
device_locks_meta_lock = threading.Lock()


def _get_device_lock(cache_key):
    with device_locks_meta_lock:
        lock = device_locks.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            device_locks[cache_key] = lock
        return lock


def _get_address_lock(address):
    """Per-VISA-address lock — serializes SCPI across all driver classes
    that share one physical USB device (e.g. Keithley 2281S supply +
    battery). Stored in `device_locks` under a sentinel key to avoid
    colliding with cache_key entries."""
    return _get_device_lock(('__address__', address))


# How long to wait for a device's lock before answering "busy". What this
# protects callers from is not a slow instrument — it is a lock whose holder is
# never coming back, which used to leave every later request for that device
# queued forever with no error and no recovery.
#
# Deliberately UNDER nets/device.py's Device.DEFAULT_TIMEOUT (10s), not equal
# to it. At 10s the busy answer and the caller's own timeout expire together,
# so the caller reports a transport failure and the structured error it was
# waiting for never arrives. A bound only helps if whoever is waiting on it is
# still listening when it fires.
_LOCK_TIMEOUT_S = 8.0

# How long the driver call itself may run before this service stops waiting on
# it and treats the device as wedged. Deliberately well above the callers' own
# timeouts: a caller giving up is normal (long integration windows, a slow
# thermocouple), a driver call that never returns at all is not, and only the
# second one warrants a restart. Expiry means the operation is stuck in native
# code that cannot be interrupted — see util/watchdog.py.
_INVOKE_DEADLINE_S = 30.0


class DeviceBusy(Exception):
    """A device's lock could not be acquired inside ``_LOCK_TIMEOUT_S``."""


class DeviceOperationTimeout(Exception):
    """A driver call blocked past ``_INVOKE_DEADLINE_S`` and was abandoned."""


def _locked_call(lock, fn, *, what, lock_timeout=None, op_timeout=None):
    """Serialize ``fn`` on ``lock``, bounding BOTH the wait and the work.

    Raises ``DeviceBusy`` if the lock is still held after ``lock_timeout``, and
    ``DeviceOperationTimeout`` if ``fn`` has not returned after ``op_timeout``.
    Both default to the module constants, read at call time so a test (or a
    future per-device override) can change them without re-importing.

    On a hang the lock is deliberately NOT released. The abandoned thread is
    still inside the driver — it holds the pyvisa session, the libusb claim, the
    LJM handle — so releasing would hand the next request a device that is
    already in use by an operation nobody can cancel, and it would wedge too.
    Holding it means later requests get a fast, honest "busy" until the
    supervisor respawns this service, which is the actual recovery.
    """
    lock_timeout = _LOCK_TIMEOUT_S if lock_timeout is None else lock_timeout
    op_timeout = _INVOKE_DEADLINE_S if op_timeout is None else op_timeout
    if not lock.acquire(timeout=lock_timeout):
        raise DeviceBusy(
            f"{what}: device still busy after {lock_timeout:.1f}s waiting for "
            f"a previous operation to finish"
        )
    wedged = False
    try:
        return run_with_deadline(fn, op_timeout, what=what,
                                 timeout_error=DeviceOperationTimeout)
    except DeviceOperationTimeout:
        wedged = True
        raise
    finally:
        if not wedged:
            lock.release()


def _request_lock_timeout(data):
    """The caller's own lock wait from ``lock_timeout_s``, or None for the default.

    A caller that has a budget of its own -- the /nets/state sweep -- has no use
    for an answer that arrives after it has stopped listening, and while it
    waits it ties up a worker that could be probing another instrument. It may
    therefore ask for a SHORTER wait. Never a longer one: the cap is what keeps
    the busy answer inside every other caller's HTTP timeout. Anything that is
    not a positive number is ignored rather than rejected, so a malformed value
    costs the caller its shortcut, not its answer.
    """
    raw = (data or {}).get('lock_timeout_s')
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return None
    return min(float(raw), _LOCK_TIMEOUT_S)


# When each device last completed an operation, by lock identity (``device_id``
# or ``address``), in this process's ``time.monotonic()``. Read by the
# /nets/state sweep, which runs in another process, through /devices/last_ok:
# it backs off an instrument that just timed out, and a success here from ANY
# caller -- a `lager supply` command, the TUI monitor -- is the evidence that
# the instrument is back and the back-off should end.
_last_ok = {}
_last_ok_lock = threading.Lock()


def _note_ok(*keys):
    """Record a completed operation under every identity the caller supplied."""
    now = time.monotonic()
    with _last_ok_lock:
        for key in keys:
            if key:
                _last_ok[str(key)] = now


# Shared pyvisa Resource cache keyed by VISA address. Lets multiple driver
# classes wrap one underlying pyvisa session — fixes the v0.16.7 Keithley
# 2281S dual-role known limitation where supply and battery drivers each
# opened their own session against the same USB device and the second one
# hit [Errno 16] Resource busy.
_visa_resources = {}                       # address -> (rm, raw_session)
_visa_resources_meta_lock = threading.Lock()

# Drivers that should share one pyvisa session per VISA address. Add a
# device_name here whenever a single physical instrument exposes more than
# one role (e.g. Keithley 2281S as both power supply and battery simulator).
_SHARED_VISA_DEVICE_NAMES = frozenset({'keithley', 'keithley_battery'})


_RESOURCE_BUSY_RETRY_DELAYS_S = (0.2, 0.5, 1.0, 2.0)


def _is_resource_busy_error(exc):
    """libusb returns 'Resource busy' / Errno 16 when a previous claim on the
    same USB device hasn't been fully released yet. This is transient — give
    the kernel a moment and the next open succeeds."""
    msg = str(exc).lower()
    return 'resource busy' in msg or 'errno 16' in msg


# Substrings that classify an error as ENODEV (libusb's "device disappeared"
# signature after USB re-enumeration — mains power-cycle of the instrument,
# accidental unplug, or USB hub port toggle). Different from a stale session:
# the file descriptor still resolves but points at nothing. Recovery requires
# evicting every cached entry for the affected address — both this driver's
# cached instance AND any sibling drivers (e.g. Keithley 2281S supply +
# battery share one address) AND the shared pyvisa session pool entry.
_ENODEV_ERROR_KEYWORDS = ('no such device', 'cannot find', 'errno 19', 'enodev')


def _is_enodev_error(exc):
    """True when the error looks like libusb ENODEV (USB re-enumeration)."""
    msg = str(exc).lower()
    return any(kw in msg for kw in _ENODEV_ERROR_KEYWORDS)


def _get_or_open_visa_resource(address):
    """Return (rm, raw_session) for `address`, opening a new pyvisa session
    on first call and reusing it on subsequent calls. Thread-safe.

    The returned `rm` is kept alive in the cache so pyvisa's GC doesn't
    invalidate the session handle.

    On `Resource busy` (libusb's async release-interface race after a recent
    close — happens when /cache/clear or a script exit just tore the session
    down), retry the open with a short exponential backoff. Other errors
    propagate immediately."""
    import pyvisa  # local import — pyvisa is optional at module import time
    import time as _time
    with _visa_resources_meta_lock:
        entry = _visa_resources.get(address)
        if entry is not None:
            logger.info(f"Reusing shared pyvisa session for {address}")
            return entry
        rm = pyvisa.ResourceManager()
        raw = None
        last_exc = None
        attempts = (0.0,) + _RESOURCE_BUSY_RETRY_DELAYS_S
        for delay in attempts:
            if delay:
                _time.sleep(delay)
            try:
                raw = rm.open_resource(address)
                break
            except Exception as e:
                last_exc = e
                if not _is_resource_busy_error(e):
                    raise
                logger.warning(
                    f"open_resource({address}) hit Resource busy; "
                    f"retrying after {delay if delay else 0.0}s"
                )
        if raw is None:
            raise last_exc
        try:
            raw.read_termination = '\n'
            raw.write_termination = '\n'
            raw.timeout = 5000  # ms; drivers can override
        except Exception:
            pass
        _visa_resources[address] = (rm, raw)
        logger.info(f"Opened shared pyvisa session for {address}")
        return rm, raw


def _close_visa_resource(address):
    """Close and remove the shared pyvisa session for `address`. Safe to
    call when no entry exists."""
    with _visa_resources_meta_lock:
        entry = _visa_resources.pop(address, None)
    if entry is None:
        return
    rm, raw = entry
    try:
        raw.close()
    except Exception as e:
        logger.warning(f"Error closing shared pyvisa raw for {address}: {e}")
    try:
        rm.close()
    except Exception as e:
        logger.warning(f"Error closing shared pyvisa rm for {address}: {e}")
    logger.info(f"Closed shared pyvisa session for {address}")


# --- Self-restart on an unrecoverable wedged VISA session -------------------
# After a USB instrument re-enumerates (mains power-cycle / USB hub-port
# toggle), the libusb claim from the now-dead session can be orphaned *inside
# this process*: the device is back on the bus but only a fresh process can
# reopen it. So we exit and let start-services.sh's supervisor respawn
# hardware_service with a clean libusb context (the TUI self-heals, ~2s blip).
# The mechanism is shared with box_http_server's USB path (lager.util.self_restart).
_HW_SELF_RESTART_STAMP = "/tmp/lager-hardware-service-self-restart"


def _looks_like_open_failure(exc):
    return _self_restart.looks_like_open_failure(exc)


def _maybe_self_restart_for_wedged_session(address, context):
    """True when a restart is scheduled. The exit comes a beat later, so the
    caller can answer with ``_restarting_response`` first (#778)."""
    return _self_restart.self_restart_after_reply(
        address, context, service="hardware_service",
        stamp_path=_HW_SELF_RESTART_STAMP)


def _restarting_response(exc):
    """The answer to a request whose failure is restarting the service.

    Without it the exit dropped the connection before any response was
    written, and the caller read "hardware service did not respond
    (Connection aborted)" over a recovery that was already under way."""
    return jsonify({'error': restarting_message(exc)}), 503


def _restart_address(address, device_id):
    """The USB address a self-restart is gated on, or None.

    A VISA net sends ``address``. A USB-202 net sends only a ``device_id``,
    ``usb202:<VISA address or serial>`` (see ``nets/device_identity.py``), so
    without this its open failures never reached the restart, and the
    inventory uldaq keeps for this process stayed blind to a re-enumerated
    unit until something else restarted the service (#729). A bare serial
    gets the USB-202's VID/PID, which is all the sysfs check needs.

    A YKUSH3 GPIO net sends ``ykush:<VISA address>``. hidapi's libusb context
    loses a hub that re-enumerated, the same wedge, so it gets the restart too.

    A LabJack U3 net sends ``labjack:<instrument>:<VISA address>``. A U3 that
    was replugged is invisible to this process's Exodriver until it restarts;
    the U3 handle reports that case by name, and only that case matches the
    open-failure markers. A T7 (``labjack:<VISA address>``, PID 0x0007) is not
    a U3 and gets no address. Neither does a Box whose USB is on a host agent
    (``LAGER_HOSTLINK``), where restarting this service cannot help.

    Other device_id families are left out on purpose: whether a restart
    helps them is a separate question.
    """
    if address:
        return address
    family, _, ident = (device_id or '').partition(':')
    if family == 'ykush':
        return ident if '::' in ident else None
    if family == 'labjack':
        if os.environ.get('LAGER_HOSTLINK') == '1':
            return None
        _model, _, visa = ident.partition(':')
        vid, pid, _serial = usb_ids_from_address(visa)
        return visa if (vid, pid) == (0x0CD5, 0x0003) else None
    if family != 'usb202' or not ident or ident == 'ANY':
        return None
    if '::' in ident:
        return ident
    return f'USB0::0x09DB::0x012B::{ident}::INSTR'


def _schedule_self_restart_for_hang(address, context):
    """Hang counterpart to ``_maybe_self_restart_for_wedged_session``.

    This service already self-restarts when a device is enumerated but
    unreachable. A driver call that HANGS is the same orphaned-context wedge
    with nothing to catch, and it is the worse of the two: the wedged thread
    cannot be killed from Python, so the device stays locked out until the
    process is replaced. Scheduled rather than run inline so the request can
    answer 504 first (see ``self_restart.schedule_self_restart_for_hang``)."""
    if not address:
        return
    _self_restart.schedule_self_restart_for_hang(
        address, context, service="hardware_service",
        stamp_path=_HW_SELF_RESTART_STAMP)


# Substrings that classify an error as a stale pyvisa session worth recreating.
# Note: 'resource' was previously here but matched 'Resource busy' — a kernel-level
# USB-claim error from a *live* concurrent session, not a stale one. That caused a
# retry loop (pop the live cache entry, then call create_device on the same address
# while the original session is still alive in this process) producing a second
# Resource busy. Removed in v0.16.7.
#
# ENODEV keywords ('no such device', 'cannot find', 'errno 19', 'enodev') added
# in 0.20.0 — libusb returns these after USB re-enumeration (e.g. instrument
# mains power-cycle) when the held file descriptor points at a device number
# the kernel has since reassigned. Detected separately via _is_enodev_error()
# so the retry path can do a more aggressive cleanup (evict siblings + force
# shared-session refresh) than for a plain stale-session error.
_VISA_SESSION_ERROR_KEYWORDS = (
    'session', 'closed', 'invalid',
    'no such device', 'cannot find', 'errno 19', 'enodev',
)

def get_net_info_hash(net_info):
    """Create a hashable representation of net_info dict

    Recursively converts unhashable types (lists, dicts) to hashable types (tuples).
    """
    if net_info is None:
        return None

    def make_hashable(obj):
        """Recursively convert unhashable types to hashable"""
        if isinstance(obj, dict):
            return tuple(sorted((k, make_hashable(v)) for k, v in obj.items()))
        elif isinstance(obj, list):
            return tuple(make_hashable(item) for item in obj)
        elif isinstance(obj, set):
            return frozenset(make_hashable(item) for item in obj)
        else:
            # Primitives (str, int, float, bool, None) are already hashable
            return obj

    return make_hashable(net_info)

@app.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    return jsonify({
        'status': 'healthy',
        'service': 'hardware-invocation-service',
        'version': SERVICE_VERSION,
        'port': SERVICE_PORT
    })


@app.route('/devices/last_ok', methods=['GET'])
def devices_last_ok():
    """Seconds since each device last completed an operation.

    Response: ``{"<device_id or address>": <age in seconds>, ...}``. Ages, not
    timestamps, so a caller in another process needs no shared clock. A device
    that has not completed an operation since this service started is absent.
    """
    now = time.monotonic()
    with _last_ok_lock:
        return jsonify({key: round(now - at, 3) for key, at in _last_ok.items()})


@app.route('/diagnose/dispatcher', methods=['GET'])
def diagnose_dispatcher():
    """Report the in-process VISA session pool + driver cache state for a
    given VISA address. Consumed by `lager diagnose <net>` (0.20.0+) to
    classify a misbehaving net as "hw_service has a stale handle" vs
    other failure modes.

    Query params:
      address   VISA address (required) — looked up in the shared session
                pool and matched against device_cache keys whose second
                element is this address.
    """
    address = (request.args.get('address') or '').strip()
    if not address:
        return jsonify({'error': 'address parameter required'}), 400

    with _visa_resources_meta_lock:
        cached_session = address in _visa_resources

    cached_drivers = []
    for cache_key, dev in list(device_cache.items()):
        # cache_key is (device_name, address) when an address was used.
        if len(cache_key) >= 2 and cache_key[1] == address:
            cached_drivers.append({
                'device_name': cache_key[0],
                'driver_class': type(dev).__name__,
            })

    return jsonify({
        'address': address,
        'cached_session': cached_session,
        'cached_drivers': cached_drivers,
        'shared_pool_size': len(_visa_resources),
    })


def _is_visa_session_error(exc):
    """Check if an exception indicates a stale VISA session."""
    error_msg = str(exc).lower()
    return any(kw in error_msg for kw in _VISA_SESSION_ERROR_KEYWORDS)


# A network-attached instrument holds a TCP connection, and a TCP connection
# that drops (instrument power-cycled, cable pulled, switch rebooted) fails
# differently from a USB session: the OS reports "Connection reset by peer" on
# the first call and "Broken pipe" on every call after. Neither matches
# _VISA_SESSION_ERROR_KEYWORDS, so the dead driver stayed in device_cache and
# the instrument stayed unusable until this service restarted, even once it
# was back on the network.
#
# Recognised by exception type first, because that is exact, and by message as
# a fallback for a driver that re-raises with only the text.
#
# Scoped to TCPIP addresses on purpose. libusb reports a stalled endpoint as
# "[Errno 32] Pipe error" -- same errno, different meaning -- and a USB device
# must keep the recovery behaviour it has today.
_DROPPED_CONNECTION_TYPES = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
_DROPPED_CONNECTION_KEYWORDS = ('broken pipe', 'connection reset', 'connection abort')


def _is_dropped_network_session(exc, address):
    """True when a TCPIP-addressed instrument's connection has dropped."""
    if not str(address or '').upper().startswith('TCPIP'):
        return False
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _DROPPED_CONNECTION_TYPES):
            return True
        current = current.__cause__ or current.__context__
    error_msg = str(exc).lower()
    return any(kw in error_msg for kw in _DROPPED_CONNECTION_KEYWORDS)


def _create_device_with_retry(module, device_name, net_info):
    """Create device with one retry on VISA session errors.

    If the first attempt fails with a session/resource error, clears the
    module's resource cache (if present) and retries once with a fresh connection.
    """
    try:
        return module.create_device(net_info)
    except Exception as e:
        if _is_visa_session_error(e):
            logger.warning(f"VISA session error creating {device_name}, clearing cache and retrying: {e}")
            if hasattr(module, 'clear_resource_cache'):
                module.clear_resource_cache()
            return module.create_device(net_info)
        raise


def _sync_device_channel(device, net_info):
    """Re-point a shared, cached multi-channel driver at the channel for THIS request.

    Multi-output instruments are cached once per address (cache_key omits the
    channel) so every channel shares a single USB/pyvisa session and avoids
    "[Errno 16] Resource busy". The trade-off: the cached instance carries a
    bound channel (e.g. self.chan) fixed to whichever net first created it.
    Net-level methods that act on that bound channel rather than an explicit
    argument — voltage()/current()/enable()/disable()/state() on the supply
    drivers — would otherwise be misrouted to the first channel (e.g. a CH2
    voltage command applied to CH1, which then rejects anything above CH1's
    limit). Drivers that can be re-pointed expose set_active_channel(); we call
    it under the per-address lock so the set-then-call is atomic against other
    channels' requests. Drivers without set_active_channel are unaffected.

    A saved net record names its channel 'pin', and the Python API sends the
    record as net_info, so 'pin' is read when 'channel' is absent -- the same
    fallback the drivers' create_device() uses. Reading 'channel' alone left
    every Net.get() call on the channel that created the instance (#731).
    """
    if not net_info:
        return
    channel = net_info.get('channel')
    if channel is None:
        channel = net_info.get('pin')
    setter = getattr(device, 'set_active_channel', None)
    if channel is None or not callable(setter):
        return
    try:
        setter(channel)
    except Exception as e:
        logger.warning(f"Could not sync device channel to {channel!r}: {e}")


# Keyword arguments whose values must never reach the log. The log is a
# world-readable file under /tmp, which the box host shares with the container.
_SECRET_KWARGS = frozenset({
    'password', 'passphrase', 'secret', 'pin',
    'private_key', 'private_key_pem', 'key_password',
})


def _redact_kwargs(kwargs):
    """A copy of ``kwargs`` for logging, with every secret value replaced."""
    if not isinstance(kwargs, dict):
        return kwargs
    return {key: ('***' if key in _SECRET_KWARGS else value)
            for key, value in kwargs.items()}


def device_import_paths(device_name):
    """The modules /invoke tries for ``device_name``, in order; the first that
    exists is used. The macOS host agent's /invoke guard reads the same list,
    so the two cannot disagree about which module a name means."""
    return [
        f'lager.{device_name}',                      # Direct: lager.rigol_dp800
        # Power group
        f'lager.power.supply.{device_name}',         # Power supplies: lager.power.supply.keysight_e36300
        f'lager.power.battery.{device_name}',        # Battery simulators: lager.power.battery.keithley
        f'lager.power.solar.{device_name}',          # Solar simulators: lager.power.solar.ea
        f'lager.power.eload.{device_name}',          # Electronic loads: lager.power.eload.rigol_dl3021
        # Measurement group
        f'lager.measurement.scope.{device_name}',    # Oscilloscopes: lager.measurement.scope.rigol_mso5000
        f'lager.measurement.thermocouple.{device_name}',  # Thermocouples
        f'lager.measurement.watt.{device_name}',     # Watt meters
        # I/O group
        f'lager.io.adc.{device_name}',               # ADC: lager.io.adc.labjack_t7
        f'lager.io.dac.{device_name}',               # DAC: lager.io.dac.labjack_t7
        f'lager.io.gpio.{device_name}',              # GPIO: lager.io.gpio.*
        # Automation group
        f'lager.automation.usb_hub.{device_name}',   # USB hubs: lager.automation.usb_hub.acroname
        f'lager.automation.arm.{device_name}',       # Robot arm: lager.automation.arm.rotrics
        f'lager.automation.webcam.{device_name}',    # Webcam
        # Protocols group
        f'lager.protocols.uart.{device_name}',       # UART
        f'lager.protocols.ble.{device_name}',        # BLE
        f'lager.protocols.wifi.{device_name}',       # WiFi
        # Legacy paths (backwards compatibility)
        f'lager.nets.mappers.{device_name}',          # Mappers: lager.nets.mappers.rigol_mso5000
        f'lager.instrument_wrappers.{device_name}',  # Instrument wrappers
    ]


@app.route('/invoke', methods=['POST'])
def invoke():
    """
    Main endpoint for invoking hardware device methods.

    Expected JSON payload:
    {
        "device": "rigol_dp800",          # Module name under lager.*
        "function": "enable_output",       # Method to call
        "args": [1],                       # Positional arguments
        "kwargs": {},                      # Keyword arguments
        "net_info": {"address": "...", ... }  # Device configuration
    }
    """
    try:
        data = request.json
        if not data:
            return jsonify({'error': 'Missing JSON payload'}), 400

        device_name = data.get('device')
        function_name = data.get('function')
        args = data.get('args', [])
        kwargs = data.get('kwargs', {})
        net_info = data.get('net_info')

        if not device_name:
            return jsonify({'error': 'Missing "device" field'}), 400
        if not function_name:
            return jsonify({'error': 'Missing "function" field'}), 400

        # Safety interlock. Deliberately here, before the device is built and
        # before the try/except that wraps the call: the stale-VISA-session
        # recovery path below re-invokes `func` a second time, and a check
        # placed next to either call site would leave the other unguarded.
        # Checking once, up front, covers both -- the arguments do not change
        # between the first attempt and the retry.
        #
        # This process is separate from the one running the test script, which
        # is what makes the interlock enforceable rather than advisory.
        #
        # The bench policy (lager.policy) is checked in the same call, for the
        # same reason: one place, before anything is built or retried.
        try:
            guarded_net = safety.check_invocation(net_info, function_name, args, kwargs)
        except (safety.SafetyViolation, safety.RateLimitExceeded, safety.UnidentifiedNet,
                policy.PolicyDenied) as violation:
            logger.warning(f"Safety interlock refused {device_name}.{function_name}: {violation}")
            return jsonify(violation.as_dict()), 403

        logger.info(f"Invoking {device_name}.{function_name}({args}, {_redact_kwargs(kwargs)}) "
                    f"with net_info={net_info}")

        # Try to get cached device or create new one
        # For multi-channel devices (e.g., Rigol DP821), cache by address to avoid "Resource busy" errors
        # Multiple channels share the same device instance, with channel passed as parameter
        address = net_info.get('address') if net_info else None
        cache_key = (device_name, address) if address else (device_name, get_net_info_hash(net_info))
        device = device_cache.get(cache_key)

        if device is None:
            import_paths = device_import_paths(device_name)

            module = None
            for import_path in import_paths:
                try:
                    module = importlib.import_module(import_path)
                    logger.info(f"Successfully imported {import_path}")
                    break
                except ModuleNotFoundError:
                    continue

            if module is None:
                logger.error(f"Module not found after trying: {import_paths}")
                return jsonify({
                    'error': f'Hardware module not found: {device_name}',
                    'details': f'Module does not exist in any of: {", ".join(import_paths)}'
                }), 404

            # Instantiate the device
            # Most hardware modules have a create function or constructor that takes net_info
            if hasattr(module, 'create_device'):
                # For instruments with multiple roles per physical USB device (Keithley
                # 2281S supply + battery), share one pyvisa session across drivers so
                # the second open doesn't hit [Errno 16] Resource busy. The driver's
                # create_device must accept a `raw_resource=` kwarg; if it doesn't, we
                # fall back to the legacy per-driver-opens-its-own-session path.
                shared_raw = None
                if address and device_name in _SHARED_VISA_DEVICE_NAMES:
                    try:
                        _, shared_raw = _get_or_open_visa_resource(address)
                    except Exception as e:
                        logger.warning(
                            f"Could not open shared pyvisa session for {address}: {e}; "
                            f"falling back to per-driver session"
                        )
                        shared_raw = None
                if shared_raw is not None:
                    logger.info(
                        f"Creating {device_name} with shared raw_resource for {address}"
                    )
                    try:
                        device = module.create_device(net_info, raw_resource=shared_raw)
                    except TypeError as te:
                        # Driver's create_device hasn't been updated yet — fall back.
                        logger.warning(
                            f"{device_name}.create_device rejected raw_resource= ({te}); "
                            f"falling back to legacy per-driver-opens-its-own-session path"
                        )
                        device = _create_device_with_retry(module, device_name, net_info)
                else:
                    logger.info(
                        f"Creating {device_name} via legacy path "
                        f"(address={address!r}, in shared list={device_name in _SHARED_VISA_DEVICE_NAMES})"
                    )
                    device = _create_device_with_retry(module, device_name, net_info)
            elif hasattr(module, 'create'):
                device = module.create(net_info)
            elif net_info:
                # Try to find a class matching the module name and instantiate it
                class_name = ''.join(word.capitalize() for word in device_name.split('_'))
                if hasattr(module, class_name):
                    device_class = getattr(module, class_name)
                    device = device_class(**net_info) if net_info else device_class()
                else:
                    # Fallback: return the module itself (for modules with top-level functions)
                    device = module
            else:
                device = module

            # For SupplyNet/BatteryNet/etc high-level wrappers, extract the low-level device
            # The mappers expect low-level device methods (e.g., enable_output(channel))
            # High-level classes like KeysightE36300 have a .device attribute with the low-level device
            if hasattr(device, 'device') and not callable(getattr(device, 'device')):
                logger.info(f"Extracting low-level device from {device.__class__.__name__}.device")
                device = device.device

            # Cache the device and its module (for retry on stale sessions)
            device_cache[cache_key] = device
            module_cache[cache_key] = module
            logger.info(f"Created and cached device: {device_name}")

        # Get the function from the device
        if not hasattr(device, function_name):
            return jsonify({
                'error': f'Function not found: {function_name}',
                'details': f'Device {device_name} does not have method {function_name}'
            }), 404

        func = getattr(device, function_name)

        # A driver method that takes the channel as an argument picks the
        # output itself. Refuse one that names another net's channel; checked
        # once, before the first call, so the stale-session retry is covered.
        try:
            safety.check_channel_args(func, args, kwargs, net_info, guarded_net, function_name)
        except safety.UnidentifiedNet as violation:
            logger.warning(f"Safety interlock refused {device_name}.{function_name}: {violation}")
            return jsonify(violation.as_dict()), 403

        # Call the function. Per-device lock serializes concurrent /invoke
        # requests targeting the same physical instrument (e.g. WS monitor
        # tick + TUI command both targeting the same Rigol DP821, or a
        # supply command + a battery command both targeting the same
        # Keithley 2281S). Without this, pyvisa raises "Query INTERRUPTED"
        # or libusb returns Resource busy on USB transfer.
        #
        # device_id: an explicit physical-device identity supplied by callers
        # whose devices have no VISA address (LabJack, USB-202, FT232H,
        # Aardvark, Phidget, Joulescope, PPK2). It is decoupled from cache_key
        # on purpose: the cache keeps a distinct driver instance per net
        # (different pins/channels), while the lock is SHARED across every net
        # and role that resolves to the same physical device — e.g. a GPIO net
        # and an ADC net on one LabJack, or watt + energy-analyzer on one
        # Joulescope — so they can never interleave I/O on the shared handle.
        device_id = net_info.get('device_id') if net_info else None
        if device_id:
            device_lock = _get_address_lock(device_id)
        elif address:
            device_lock = _get_address_lock(address)
        else:
            device_lock = _get_device_lock(cache_key)

        what = f"{device_name}.{function_name}"
        lock_timeout = _request_lock_timeout(data)

        def _call_device():
            _sync_device_channel(device, net_info)
            return func(*args, **kwargs)

        try:
            # Bounded on both sides — see _locked_call. A wedged open_resource
            # (which blocks in libusb before the 5s VISA I/O timeout is even
            # set) or a hung native driver call used to leave every later
            # /invoke thread for this device queued forever.
            result = _locked_call(device_lock, _call_device, what=what,
                                  lock_timeout=lock_timeout)
            _note_ok(device_id, address)

            # Return the result
            # Note: EnumEncoder is handled by device.py when it decodes the response
            return jsonify(result)

        except DeviceBusy as e:
            logger.warning(f"Device busy for {what}: {e}")
            return jsonify({'error': f'device-busy: {e}'}), 503

        except DeviceOperationTimeout as e:
            logger.error(f"Device operation hung for {what}: {e}")
            _schedule_self_restart_for_hang(
                address or device_id, f"{what} (hung)")
            return jsonify({'error': f'invoke-timeout: {e}'}), 504

        except Exception as e:
            # A driver error that is already a sentence for the user, and not
            # a failure: the PicoScope daemon saying its unit is still opening
            # (#682). Passed on as it is, marked so /net/command adds no
            # prefix either, and kept out of the stale-session recovery below.
            if getattr(e, 'show_as_is', False):
                logger.warning(f"{what} refused: {e}")
                return jsonify({'error': str(e), 'error_type': 'not-ready'}), 503

            # Check if this is a stale VISA session error on a cached device,
            # or a network instrument whose connection dropped. Both mean the
            # cached driver is dead and a fresh one may work.
            mod = module_cache.get(cache_key)
            if ((_is_visa_session_error(e) or _is_dropped_network_session(e, address))
                    and mod and hasattr(mod, 'create_device')):
                logger.warning(f"VISA session error on cached {device_name}.{function_name}, recreating device: {e}")
                # Remove stale device from cache and release its USB claim before
                # opening a new session on the same address. Without the close,
                # libusb refuses the second open with [Errno 16] Resource busy
                # because the popped instance is still alive in this process and
                # still holds the claim — reproduced on Keithley 2281S battery
                # TUI + concurrent battery CLI.
                old_device = device_cache.pop(cache_key, None)
                if old_device is not None:
                    _close_device(old_device, cache_key)
                # ENODEV (USB re-enumeration: instrument mains-cycle, accidental
                # unplug, USB hub port toggle) invalidates every cached session
                # for this address, not just the calling driver's. Evict siblings
                # so a subsequent call against a different role on the same
                # physical instrument (e.g. Keithley supply when battery just
                # hit ENODEV) doesn't reuse a stale fd and EBUSY/ENODEV again.
                is_enodev = _is_enodev_error(e)
                if is_enodev and address:
                    sibling_keys = [
                        k for k in list(device_cache.keys())
                        if len(k) > 1 and k[1] == address
                    ]
                    for sib_key in sibling_keys:
                        sib = device_cache.pop(sib_key, None)
                        if sib is not None:
                            logger.warning(f"ENODEV cascade: evicting sibling cache entry {sib_key}")
                            _close_device(sib, sib_key)
                # Clear the module's resource cache if available
                if hasattr(mod, 'clear_resource_cache'):
                    mod.clear_resource_cache()
                # If this driver shares one pyvisa session per address with a
                # sibling driver (Keithley dual-role), refresh the shared
                # session: the underlying pyvisa handle is the same one that
                # just raised, so reusing it would produce the same error.
                # Closing and reopening releases the USB claim and gives both
                # drivers a clean session.
                #
                # On ENODEV, force-close the shared pool entry for this address
                # even for non-shared drivers — the cached pyvisa session holds
                # a stale fd after USB re-enumeration regardless of which driver
                # owns it. Reopen only for drivers that actually share.
                shared_raw = None
                should_close_shared = address and (
                    device_name in _SHARED_VISA_DEVICE_NAMES or is_enodev
                )
                if should_close_shared:
                    _close_visa_resource(address)
                if address and device_name in _SHARED_VISA_DEVICE_NAMES:
                    try:
                        _, shared_raw = _get_or_open_visa_resource(address)
                    except Exception as e2:
                        logger.warning(
                            f"Could not reopen shared pyvisa session for {address} during retry: {e2}; "
                            f"falling back to per-driver session"
                        )
                        shared_raw = None
                # Recreate device and retry the call once. Same per-device
                # lock — cache_key is unchanged, so retries serialize too.
                try:
                    if shared_raw is not None:
                        try:
                            device = mod.create_device(net_info, raw_resource=shared_raw)
                        except TypeError:
                            device = mod.create_device(net_info)
                    else:
                        device = mod.create_device(net_info)
                    if hasattr(device, 'device') and not callable(getattr(device, 'device')):
                        device = device.device
                    device_cache[cache_key] = device
                    func = getattr(device, function_name)

                    def _call_fresh_device():
                        _sync_device_channel(device, net_info)
                        return func(*args, **kwargs)

                    result = _locked_call(device_lock, _call_fresh_device,
                                          what=f"{what} (retry)",
                                          lock_timeout=lock_timeout)
                    _note_ok(device_id, address)
                    return jsonify(result)
                except DeviceBusy as busy_e:
                    logger.warning(f"Device busy retrying {what}: {busy_e}")
                    return jsonify({'error': f'device-busy: {busy_e}'}), 503
                except DeviceOperationTimeout as hang_e:
                    # The freshly recreated session hung too — the device is
                    # not merely stale, this process cannot talk to it at all.
                    logger.error(f"Device operation hung retrying {what}: {hang_e}")
                    _schedule_self_restart_for_hang(
                        address or device_id, f"{what} (hung on recovery retry)")
                    return jsonify({'error': f'invoke-timeout: {hang_e}'}), 504
                except Exception as retry_e:
                    logger.error(f"Retry also failed for {device_name}.{function_name}: {retry_e}")
                    logger.error(traceback.format_exc())
                    # Recovery (evict + reopen + retry) failed for a stale
                    # session/ENODEV error. If the device is still on the bus,
                    # this is the orphaned-libusb-claim wedge — only a fresh
                    # process clears it.
                    if address and _maybe_self_restart_for_wedged_session(
                            address, f"{device_name}.{function_name} (recovery retry failed)"):
                        return _restarting_response(retry_e)
                    return jsonify({
                        'error': f'Function call failed (after retry): {str(retry_e)}',
                    }), 500

            logger.error(f"Error calling {device_name}.{function_name}: {e}")
            logger.error(traceback.format_exc())
            # A non-session error path can still be a failure to OPEN the
            # session (e.g. the per-driver fallback open after the shared
            # reopen failed). Treat an enumerated-but-unreopenable device as a
            # wedge and let the supervisor respawn us with a clean libusb state.
            restart_address = _restart_address(address, device_id)
            if (restart_address and _looks_like_open_failure(e)
                    and _maybe_self_restart_for_wedged_session(
                        restart_address, f"{device_name}.{function_name} (open failed)")):
                return _restarting_response(e)
            return jsonify({
                'error': f'Function call failed: {str(e)}',
            }), 500

    except Exception as e:
        logger.error(f"Error in /invoke: {e}")
        logger.error(traceback.format_exc())
        # A failure to OPEN the session can surface here too — e.g. a cache-miss
        # tick where create_device's per-driver open fails after the device
        # re-enumerated. Same wedge: if the device is on the bus but unreopenable
        # in-process, let the supervisor respawn us with a clean libusb context.
        _net_info = locals().get('net_info')
        _addr = _restart_address(
            locals().get('address'),
            _net_info.get('device_id') if isinstance(_net_info, dict) else None)
        if _addr and _looks_like_open_failure(e) and _maybe_self_restart_for_wedged_session(
                _addr,
                f"{locals().get('device_name', '?')}.{locals().get('function_name', '?')} "
                f"(open failed, top-level)"):
            return _restarting_response(e)
        return jsonify({
            'error': f'Internal server error: {str(e)}',
        }), 500

def _close_device(device, cache_key):
    """
    Close a device and release its VISA/USB resources.

    Tries multiple approaches to close the device:
    1. close() method (standard pattern)
    2. instr.instr.close() (InstrumentWrap pattern)
    3. instr.close() (direct VISA resource)
    4. visa_resource.close() (alternative pattern)
    """
    try:
        # Try close() method first (standard pattern)
        if hasattr(device, 'close') and callable(device.close):
            device.close()
            return True
        # Fallback: close underlying VISA resource directly
        elif hasattr(device, 'instr'):
            if hasattr(device.instr, 'instr') and hasattr(device.instr.instr, 'close'):
                device.instr.instr.close()
                return True
            elif hasattr(device.instr, 'close'):
                device.instr.close()
                return True
        # For drivers using visa_resource attribute
        elif hasattr(device, 'visa_resource') and device.visa_resource:
            device.visa_resource.close()
            return True
    except Exception as e:
        logger.warning(f"Error closing device {cache_key}: {e}")
    return False


# Non-VISA subsystems whose drivers hold an exclusive USB claim inside THIS
# process. Each entry: (module path, cache style). "class" = BaseDispatcher
# subclass with a class-level _driver_cache reachable via the module's
# `_dispatcher` singleton; "module" = a module-level `_driver_cache` dict
# (guarded by `_driver_cache_lock`). LabJack is handled separately via its
# singleton handle. VISA instruments (supply/battery/eload) are deliberately
# excluded — their shared pyvisa sessions must persist (see clear_cache()).
_DIRECT_USB_DISPATCHERS = [
    ('lager.io.gpio.dispatcher', 'class'),
    ('lager.io.adc.dispatcher', 'class'),
    ('lager.io.dac.dispatcher', 'class'),
    ('lager.measurement.watt.dispatcher', 'class'),
    ('lager.measurement.energy_analyzer.dispatcher', 'class'),
    # Phidget22 direct-USB attachment is exclusive across processes (attaching
    # one channel blocks the whole VINT hub for other processes; only the
    # Phidget Network Server — which the box does not run — allows sharing),
    # so a cached PhidgetThermocouple would starve `lager python` scripts that
    # call Net.get(..., Thermocouple) -> openWaitForAttachment.
    ('lager.measurement.thermocouple.dispatcher', 'class'),
    ('lager.protocols.spi.dispatcher', 'module'),
    ('lager.protocols.i2c.dispatcher', 'module'),
]

# Driver classes with their OWN per-serial singleton cache (cls._instances,
# gated by _initialized in __init__), separate from the dispatcher caches
# above. Closing one of these via the dispatcher cache alone is not enough:
# the closed instance stays in _instances, the next /invoke gets it back from
# __new__ (with __init__ early-returning on _initialized), and every read
# fails "not connected" until hardware_service restarts. Their clear_cache()
# closes instances AND empties _instances so the next /invoke reconstructs
# and reopens the device. The energy-analyzer wrappers are listed too because
# they mirror the pattern while delegating to the watt-class singletons.
_SINGLETON_DRIVER_CLASSES = [
    ('lager.measurement.watt.joulescope_js220', 'JoulescopeJS220'),
    ('lager.measurement.watt.ppk2_watt', 'PPK2Watt'),
    ('lager.measurement.watt.yocto_watt', 'YoctoWatt'),
    ('lager.measurement.energy_analyzer.joulescope_energy', 'JoulescopeEnergyAnalyzer'),
    ('lager.measurement.energy_analyzer.ppk2_energy', 'PPK2EnergyAnalyzer'),
    # Same per-channel singleton pattern (_instances + _initialized): evicting
    # the dispatcher cache alone would hand the next /invoke a closed Phidget.
    ('lager.measurement.thermocouple.phidget', 'PhidgetThermocouple'),
]

# hardware_service adapters cached directly in `device_cache` (keyed by
# (device_name, ...)) that hold an open serial/USB handle rather than caching
# it in a dispatcher. These must be closed and evicted on release so a
# `lager python` script can open the same port without contending with our
# warm handle (the adapter reopens lazily on the next /invoke). VISA-backed
# entries stay untouched — see the shared-session note above.
_DIRECT_USB_DEVICE_CACHE_NAMES = ('arm_hs',)


def _try_close_driver(drv):
    """Close a cached hardware driver via close() or _close() (best-effort)."""
    for meth in ('close', '_close'):
        fn = getattr(drv, meth, None)
        if callable(fn):
            try:
                fn()
            except Exception as e:
                logger.warning(f"Error closing driver {type(drv).__name__}: {e}")
            return True
    return False


def _release_direct_usb_claims():
    """Release every exclusive USB claim held by non-VISA drivers.

    Tier-1 :9000 net commands route through hardware_service, which keeps each
    device's driver cached (and its USB session open) for warm-path latency.
    ``lager python`` scripts talk to the same physical device directly in a
    child process and fail with an exclusive-claim error (LabJack LJM 1230,
    libusb ``Resource busy``) if we don't yield first.

    Closes and evicts the cached drivers for LabJack (shared LJM handle),
    FT232H, Aardvark, USB-202, Joulescope, PPK2, Phidget thermocouples, and
    the Dexarm arm's serial handle across the GPIO/ADC/DAC/SPI/I2C/watt/
    energy/thermocouple/arm subsystems. Shared pyvisa sessions (supply/
    battery/eload) are NOT touched — tearing those down on every script exit
    is the v0.16.8 regression that reintroduced ``[Errno 16] Resource busy``.
    """
    released = []

    # LabJack T7: single LJM handle shared across GPIO/ADC/DAC/SPI/I2C.
    try:
        from lager.io.labjack_handle import force_close_labjack
        force_close_labjack()
        released.append('labjack')
    except Exception as e:
        logger.warning(f"Failed to release LabJack claim: {e}")

    # LabJack UD series (U3/U6): same reason the T7 needs an explicit call.
    # Draining the ADC/DAC/GPIO dispatcher caches below is NOT enough, because
    # _try_close_driver() looks for close()/_close() on the *driver instance*
    # and a UD device object lives in its own manager, shared across all three
    # roles. Evicting the drivers would leave the USB claim held with nothing
    # left pointing at it -- the orphaned-claim case this function exists to
    # prevent.
    try:
        from lager.io.labjack_ud_handle import close_all_ud_devices
        close_all_ud_devices()
        released.append('labjack_ud')
    except Exception as e:
        logger.warning(f"Failed to release LabJack UD claim: {e}")

    # Per-instance USB drivers (FT232H, Aardvark, USB-202, Joulescope, PPK2):
    # close each cached driver, then clear the cache so the next /invoke
    # recreates and reopens it cleanly.
    for module_path, style in _DIRECT_USB_DISPATCHERS:
        try:
            mod = importlib.import_module(module_path)
        except Exception as e:
            logger.debug(f"release: skip {module_path}: {e}")
            continue
        try:
            if style == 'class':
                # Drain via popitem() (atomic under the GIL) instead of
                # snapshot-then-clear: BaseDispatcher._driver_cache has no
                # lock, so a concurrent /invoke could insert a driver between
                # the snapshot and clear_cache(), evicting it WITHOUT closing
                # it — an orphaned USB claim no later release can find. The
                # while-loop re-check closes mid-drain inserts too; anything
                # cached after the loop exits stays tracked (benign: the
                # script just races normally and the next release catches it).
                cache = type(mod._dispatcher)._driver_cache
                while cache:
                    try:
                        _, drv = cache.popitem()
                    except KeyError:
                        break
                    _try_close_driver(drv)
            else:  # module-level dict + lock
                lock = getattr(mod, '_driver_cache_lock', None)
                cache = mod._driver_cache
                if lock is not None:
                    with lock:
                        for drv in list(cache.values()):
                            _try_close_driver(drv)
                        cache.clear()
                else:
                    for drv in list(cache.values()):
                        _try_close_driver(drv)
                    cache.clear()
            released.append(module_path)
        except Exception as e:
            logger.warning(f"release: failed for {module_path}: {e}")

    # FTDI GPIO controllers are shared per channel and outlive any one
    # driver object, so release them at class level too: a driver evicted
    # from a cache without _close() would otherwise keep its channel claimed.
    # Releasing leaves the pins driven (see ft232h_gpio.py).
    try:
        from lager.io.gpio.ft232h_gpio import FT232HGPIO
        if FT232HGPIO.release_all_channels():
            released.append('ftdi_gpio')
    except Exception as e:
        logger.warning(f"Failed to release FTDI GPIO channels: {e}")

    # Purge driver-class singleton caches (see _SINGLETON_DRIVER_CLASSES).
    # sys.modules lookup instead of import: if the module was never imported,
    # no singleton exists and there is nothing to close.
    for module_path, cls_name in _SINGLETON_DRIVER_CLASSES:
        mod = sys.modules.get(module_path)
        if mod is None:
            continue
        try:
            getattr(mod, cls_name).clear_cache()
            released.append(cls_name)
        except Exception as e:
            logger.warning(f"release: singleton clear failed for {cls_name}: {e}")

    # Adapters holding a direct serial/USB handle in device_cache (e.g. the
    # Dexarm's serial port via arm_hs). Close + evict so the script can open
    # the port; the next /invoke recreates the adapter and reopens it.
    for cache_key in list(device_cache.keys()):
        if cache_key and cache_key[0] in _DIRECT_USB_DEVICE_CACHE_NAMES:
            device = device_cache.pop(cache_key, None)
            module_cache.pop(cache_key, None)
            if device is not None:
                _close_device(device, cache_key)
                released.append(cache_key[0])

    logger.info(f"Released direct USB claims for lager python handoff: {released}")
    return released


@app.route('/cache/release_direct_usb', methods=['POST'])
def release_direct_usb_cache():
    """Release non-VISA USB claims owned by hardware_service.

    Scoped alternative to ``/cache/clear``: closes the LabJack/FT232H/Aardvark/
    USB-202/Joulescope/PPK2/Phidget drivers so a ``lager python`` child process
    can open them directly, while retaining shared pyvisa sessions
    (supply/battery/eload). Consumed by the python execution service before
    spawning a script.
    """
    released = _release_direct_usb_claims()
    return jsonify({'released': released})


@app.route('/cache/clear', methods=['POST'])
def clear_cache():
    """Clear the device cache and close non-shared VISA/USB resources.

    v0.16.8 note: shared pyvisa sessions (dual-role instruments — see
    `_SHARED_VISA_DEVICE_NAMES`) are deliberately retained. The shared
    session is meant to persist for the container's lifetime so that
    multiple driver classes (e.g. Keithley 2281S supply + battery) can
    wrap one underlying USB session; tearing it down on every CLI script
    exit (the v0.16.5 band-aid that older `lager python` clients still
    emit on every script exit / SIGINT / BrokenPipeError) re-introduced
    the libusb release-interface race that surfaced as
    `[Errno 16] Resource busy` on the next supply or battery command.
    Cached drivers ARE still closed and dropped from `device_cache`, so
    a wedged driver can recover by being recreated on the next call —
    and because the shared raw session stays open, that recreate hits
    pyvisa instantly without a USB renegotiation.

    To force-reset a shared pyvisa session (e.g. after unplugging a USB
    instrument or for diagnostic purposes), use `POST /cache/clear_all`.
    """
    global device_cache
    closed_count = 0
    error_count = 0

    for cache_key, device in list(device_cache.items()):
        if _close_device(device, cache_key):
            closed_count += 1
        else:
            error_count += 1

    total_count = len(device_cache)
    device_cache.clear()
    module_cache.clear()
    with device_locks_meta_lock:
        device_locks.clear()
    with _visa_resources_meta_lock:
        retained = len(_visa_resources)
    logger.info(
        f"Cleared device cache: {closed_count} closed, {error_count} errors, "
        f"{retained} shared visa session(s) retained "
        f"(use /cache/clear_all to force-close)"
    )
    return jsonify({
        'status': 'success',
        'cleared': total_count,
        'closed': closed_count,
        'errors': error_count,
        'shared_retained': retained,
    })


@app.route('/cache/clear_all', methods=['POST'])
def clear_cache_all():
    """Clear the device cache AND force-close every shared pyvisa session.

    This is the pre-v0.16.8 behavior of `/cache/clear`. It is rarely the
    right thing to call automatically — see the docstring on
    `clear_cache()`. Use it after physically unplugging/replugging a USB
    instrument when you specifically need to drop the kernel's cached
    interface descriptor.
    """
    global device_cache
    closed_count = 0
    error_count = 0

    for cache_key, device in list(device_cache.items()):
        if _close_device(device, cache_key):
            closed_count += 1
        else:
            error_count += 1

    total_count = len(device_cache)
    device_cache.clear()
    module_cache.clear()
    with device_locks_meta_lock:
        device_locks.clear()
    with _visa_resources_meta_lock:
        shared_addresses = list(_visa_resources.keys())
    for addr in shared_addresses:
        _close_visa_resource(addr)
    logger.info(
        f"Cleared device cache (force-all): {closed_count} closed, "
        f"{error_count} errors, {len(shared_addresses)} shared visa "
        f"session(s) closed"
    )
    return jsonify({
        'status': 'success',
        'cleared': total_count,
        'closed': closed_count,
        'errors': error_count,
        'shared_closed': len(shared_addresses),
    })

@app.route('/cache/stats', methods=['GET'])
def cache_stats():
    """Get cache statistics"""
    return jsonify({
        'cached_devices': len(device_cache),
        'devices': [
            {'name': device_name, 'net_info': dict(net_info) if net_info else None}
            for (device_name, net_info) in device_cache.keys()
        ]
    })

# ---------------------------------------------------------------------------
# LabJack T7 batch register read — consumed by box_http_server /nets/state.
# Lives here (not in box_http_server) because hardware_service is the single
# process that owns the LabJack USB handle.
# ---------------------------------------------------------------------------

_DIO_OFFSETS = {"FIO": 0, "EIO": 8, "CIO": 16, "MIO": 20}


def _batch_pin(net):
    """The pin a batch_read entry names, as sent: ``""`` only when it is absent.

    ``net.get("pin") or ""`` turned an integer pin of 0 into ``""``, so FIO0
    read as having no pin and AIN0/DAC0 became an empty register name -- which
    fails the one ``eReadNames`` call for every ADC (or DAC) net on the T7.
    """
    pin = net.get("pin")
    return "" if pin is None else pin


def _dio_bit_position(pin_str):
    """Map a LabJack T7 pin name to its DIO bit position (0-22), or None."""
    import re
    pin = str(pin_str).strip().upper()
    for prefix, base in _DIO_OFFSETS.items():
        m = re.match(rf'^{prefix}(\d+)$', pin)
        if m:
            return base + int(m.group(1))
    try:
        return int(pin)
    except (ValueError, TypeError):
        return None


# NOTE: this batch read deliberately writes NOTHING.
#
# It used to write AIN config first -- _RANGE 10.0, _NEGATIVE_CH 199,
# _RESOLUTION_INDEX 0, _SETTLING_US 0 -- to avoid "inheriting stale
# differential-mode config from a previous tool". But that config is not stale;
# it is the caller's. `lager nets state` is a read-only display, and forcing
# every channel to single-ended +/-10V silently destroyed a deliberately
# configured differential pair or a chosen resolution/settling, mid-measurement,
# for anyone who happened to list state.
#
# This is the same defect class as the unconditional GPIO dev.input() that was
# removed from this path earlier: the caller asked what the state WAS, not to
# change it. AIN channels are now read as configured. If a channel cannot be
# read as it stands, it reports unknown rather than being reconfigured.


@app.route('/labjack/batch_read', methods=['POST'])
def labjack_batch_read():
    """Read GPIO/ADC/DAC state for multiple nets on one LabJack in a single
    handle session.

    Serialises against concurrent gpo/gpi/adc/dac commands by taking the same
    per-device lock ``/invoke`` takes -- the caller sends ``device_id`` so both
    sides key on one identity. GPIO reads use DIO_DIRECTION + DIO_STATE
    registers (no per-pin eReadName, so no direction mutation on EIO/CIO/MIO),
    and nothing in this handler writes to the device.

    Payload::

        {"nets": [
            {"name": "EIO_RESET", "role": "gpio", "pin": "EIO3"},
            {"name": "VBAT",      "role": "adc",  "pin": "0"},
            {"name": "DAC_OUT",   "role": "dac",  "pin": "0"}
        ]}

    Response::

        {"EIO_RESET": "HIGH (1)", "VBAT": "3.3012V", "DAC_OUT": "1.5000V"}

    Nets that cannot be read come back as ``null``.
    """
    from lager.io.labjack_handle import get_labjack_handle, ljm as ljm_mod, _LJM_ERR

    data = request.get_json(force=True, silent=True)
    if not data or not isinstance(data.get("nets"), list):
        return jsonify({"error": "payload must contain a 'nets' list"}), 400

    nets = data["nets"]
    results = {n.get("name", ""): None for n in nets}

    if ljm_mod is None:
        logger.debug("labjack/batch_read: LJM not available: %s", _LJM_ERR)
        return _batch_read_response(results, f"LabJack LJM library not available: {_LJM_ERR}")

    # Lock on the identity the CALLER resolved. /invoke locks on `device_id`
    # from _physical_device_id() -- "labjack:" + the net's address -- so a
    # constant here would take a DIFFERENT lock object on any bench whose
    # LabJack net carries an address, and the batch read would interleave with
    # a concurrent gpo/gpi/adc on the same handle. That is the contention this
    # endpoint exists to avoid. "labjack:ANY" remains the fallback only because
    # it is what _physical_device_id itself yields for an address-less record.
    device_id = data.get("device_id") or "labjack:ANY"
    device_lock = _get_address_lock(device_id)
    lock_timeout = _request_lock_timeout(data) or _LOCK_TIMEOUT_S
    # Bounded like /invoke's: this endpoint takes the SAME lock, so a wedged
    # /invoke that never released it would otherwise hang every /nets/state
    # sweep of this LabJack -- the exact pile-up the bound exists to stop.
    # Nets that cannot be read report null, which is this endpoint's contract
    # for an unreadable device. The body stays that contract on a busy lock;
    # the X-Lager-Device-Busy header says why, for a caller that wants to tell
    # "busy" from "read nothing" without a key that could collide with a net.
    if not device_lock.acquire(timeout=lock_timeout):
        logger.warning("labjack/batch_read: device busy after %.1fs; "
                       "reporting %d net(s) as unknown",
                       lock_timeout, len(nets))
        resp = jsonify(results)
        resp.headers['X-Lager-Device-Busy'] = '1'
        return resp
    errors = []
    # The error each failing group raised, by the net names that group covers,
    # so two groups failing for different reasons each name their own cause
    # instead of every null net showing whichever group failed first.
    net_errors = {}
    try:
        try:
            handle = get_labjack_handle()

            gpio_nets = [n for n in nets if n.get("role") == "gpio"]
            adc_nets = [n for n in nets if n.get("role") == "adc"]
            dac_nets = [n for n in nets if n.get("role") == "dac"]

            if gpio_nets:
                try:
                    dir_bits = int(ljm_mod.eReadName(handle, "DIO_DIRECTION"))
                    state_bits = int(ljm_mod.eReadName(handle, "DIO_STATE"))
                    for n in gpio_nets:
                        pin = _batch_pin(n)
                        bit = _dio_bit_position(pin)
                        if bit is None:
                            continue
                        val = (state_bits >> bit) & 1
                        results[n["name"]] = "HIGH (1)" if val else "LOW (0)"
                except Exception as e:
                    logger.debug("batch_read gpio: %s", e)
                    errors.append(f"gpio: {e}")
                    for n in gpio_nets:
                        net_errors.setdefault(n.get("name", ""), f"gpio: {e}")

            if adc_nets:
                try:
                    ain_names, ain_ordered = [], []
                    for n in adc_nets:
                        pin = _batch_pin(n)
                        try:
                            ch = f"AIN{int(pin)}"
                        except (ValueError, TypeError):
                            ch = str(pin)
                        ain_names.append(ch)
                        ain_ordered.append(n)
                    values = ljm_mod.eReadNames(handle, len(ain_names), ain_names)
                    for n, v in zip(ain_ordered, values):
                        results[n["name"]] = "%.4fV" % float(v)
                except Exception as e:
                    logger.debug("batch_read adc: %s", e)
                    errors.append(f"adc: {e}")
                    for n in adc_nets:
                        net_errors.setdefault(n.get("name", ""), f"adc: {e}")

            if dac_nets:
                try:
                    dac_names, dac_ordered = [], []
                    for n in dac_nets:
                        pin = _batch_pin(n)
                        try:
                            ch = f"DAC{int(pin)}"
                        except (ValueError, TypeError):
                            ch = str(pin)
                        dac_names.append(ch)
                        dac_ordered.append(n)
                    values = ljm_mod.eReadNames(handle, len(dac_names), dac_names)
                    for n, v in zip(dac_ordered, values):
                        results[n["name"]] = "%.4fV" % float(v)
                except Exception as e:
                    logger.debug("batch_read dac: %s", e)
                    errors.append(f"dac: {e}")
                    for n in dac_nets:
                        net_errors.setdefault(n.get("name", ""), f"dac: {e}")

        except Exception as e:
            logger.warning("labjack/batch_read failed: %s", e)
            errors.append(str(e))
            for n in nets:
                net_errors.setdefault(n.get("name", ""), str(e))
    finally:
        device_lock.release()

    if any(v is not None for v in results.values()):
        _note_ok(device_id)
    return _batch_read_response(results, errors[0] if errors else None,
                                net_errors)


_DEVICE_ERROR_HEADER_MAX = 300
# Bound on the whole per-net X-Lager-Device-Errors value. Entries that would
# push it past this are left out; those nets fall back to the single header.
_DEVICE_ERRORS_HEADER_MAX = 4000


def _header_line(error):
    """One bounded ASCII line from a driver error, safe for a header value."""
    line = " ".join(str(error).split())
    return line.encode('ascii', 'replace').decode('ascii')[:_DEVICE_ERROR_HEADER_MAX]


def _batch_read_response(results, error, net_errors=None):
    """The batch-read body, plus why nets came back null when that is known.

    The body keeps its contract (net name to value, null when unreadable). The
    X-Lager-Device-Error header carries the driver's error, one line and
    bounded, so `lager nets state` can show "LJM library not available" or
    "not found on USB" instead of a generic "no value from instrument". It is
    left off when every net was read.

    ``net_errors`` maps a net name to the error of the group that failed to
    read it. When the null nets do not all share one cause, the
    X-Lager-Device-Errors header also carries a JSON object of net name to
    its own bounded one-line error, so each net can name its own cause; the
    single header stays for callers that read only that one.
    """
    resp = jsonify(results)
    null_nets = [name for name, v in results.items() if v is None]
    if error and null_nets:
        resp.headers['X-Lager-Device-Error'] = _header_line(error)
    if net_errors and null_nets:
        per_net = {name: _header_line(net_errors[name])
                   for name in null_nets if name in net_errors}
        if len(set(per_net.values())) > 1:
            kept = {}
            size = 2
            for name, line in per_net.items():
                entry = len(json.dumps({name: line})) - 1
                if size + entry > _DEVICE_ERRORS_HEADER_MAX:
                    continue
                kept[name] = line
                size += entry
            if kept:
                resp.headers['X-Lager-Device-Errors'] = json.dumps(
                    kept, ensure_ascii=True, separators=(",", ":"))
    return resp


def _cleanup_device_cache():
    """Cleanup function called on normal process exit."""
    global device_cache, module_cache
    logger.info("Cleaning up device cache on exit...")
    for cache_key, device in list(device_cache.items()):
        _close_device(device, cache_key)
    device_cache.clear()
    module_cache.clear()
    # Close any shared pyvisa sessions opened for dual-role instruments.
    with _visa_resources_meta_lock:
        shared_addresses = list(_visa_resources.keys())
    for addr in shared_addresses:
        _close_visa_resource(addr)


# Register cleanup handler for normal process exit
atexit.register(_cleanup_device_cache)


def start_power_up_watch():
    """Start the thread that drives declared power-up levels after a power cycle.

    It takes the same per-device locks as ``/invoke``, so it never interleaves
    with a gpo/gpi call on the same part. A failure to start is logged and
    never stops the service.
    """
    try:
        from lager import power_up_watch
        power_up_watch.start(lock_for=_get_device_lock)
    except Exception:
        logger.exception("power-up watch did not start")


def run_service():
    """Run the hardware invocation service"""
    logger.info(f"Starting Lager Hardware Invocation Service v{SERVICE_VERSION}")
    logger.info(f"Listening on {SERVICE_HOST}:{SERVICE_PORT}")
    logger.info(f"Endpoints:")
    logger.info(f"  POST /invoke - Invoke hardware device methods")
    logger.info(f"  GET  /health - Health check")
    logger.info(f"  POST /cache/clear - Clear device cache (retains shared pyvisa sessions)")
    logger.info(f"  POST /cache/clear_all - Clear device cache AND force-close shared pyvisa sessions")
    logger.info(f"  GET  /cache/stats - Get cache statistics")
    logger.info(f"  POST /labjack/batch_read - Batch register read for nets state")

    start_power_up_watch()

    # Run Flask app with threading
    # Using threaded=True for concurrent request handling
    app.run(
        host=SERVICE_HOST,
        port=SERVICE_PORT,
        debug=False,
        threaded=True
    )

if __name__ == '__main__':
    run_service()
