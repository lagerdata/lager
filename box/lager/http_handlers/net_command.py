# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Generic net command HTTP handler for the Lager Box HTTP server.

A single endpoint — POST /net/command — that drives any configured net via a
role-keyed action dispatch table, using the high-level Net API. Running inside
the long-lived box_http_server process (instead of a freshly-spawned
`lager python` subprocess) skips the per-call interpreter startup + `lager`
import + device-open, so these commands get the same warm path as the
supply/battery/usb /command endpoints.

This is the consolidation point that lets the rest of the instruments (GPIO,
ADC, DAC, e-load, thermocouple, dmm, watt-meter, spi, i2c, energy-analyzer, and
later scope/...) stop round-tripping through /python. Tier 1 + the
bus/measurement roles are implemented here; new instruments are added as
entries in ROLE_ACTIONS.

Request body:
    { "netname": "gpi1", "action": "input", "params": { ... } }
    # "role" is optional; the box resolves it from saved_nets.json and is
    # authoritative. If a role is supplied it is verified, not trusted.

Response:
    { "success": true,  "action": "input", "message": "HIGH (1)", "value": 1 }
    { "success": false, "error": "Net 'gpi1' not found" }
"""
import importlib
import logging
import math
import os

from flask import Flask, request, jsonify

from lager.arm_hs import validate_move_timeout
from lager.nets.net import Net
from lager.nets.device import ConnectionFailed, DeviceError, Device
from lager.nets.device_identity import (
    address_from_rec as _address_from_rec,
    hardware_service_net_info as _hardware_service_net_info,
    physical_device_id as _physical_device_id,
)
from lager.dispatchers import helpers
from lager.drivers.errors import DriverBusy, DriverFailed, DriverTimeout, DriverUnavailable
from lager.exceptions import LagerBackendError
from lager.policy import PolicyDenied

from .bench_fault import fault_body, refusal_reason

logger = logging.getLogger(__name__)


class NetNotFound(Exception):
    """Raised when a netname (optionally + role) is not in saved_nets.json."""


class UnknownAction(Exception):
    """Raised when an action is not valid for the net's role.

    Carries the action name; the route wraps it in a sentence.
    """


class WrongNetForAction(UnknownAction):
    """Raised when the action is real but this net is the wrong one for it.

    Carries a whole sentence rather than an action name, because it has more
    to say than that something is unknown -- which net to use instead. A
    subclass so that callers catching UnknownAction still see it, and it
    still answers 400.
    """


# ---------------------------------------------------------------------------
# Result helpers — every action returns {"message": str, "value": <optional>}.
# ---------------------------------------------------------------------------

def _ok(message, value=None, warnings=None):
    out = {"message": message}
    if value is not None:
        out["value"] = value
    # Omitted when empty, so a box that has nothing to say sends nothing new.
    # An older CLI reads `message`, `value` and `error` only, so it ignores
    # this key rather than breaking on it.
    if warnings:
        out["warnings"] = [str(w) for w in warnings]
    return out


def _ok_read(value, unit):
    # Rounded to 12 significant digits, then printed as Python prints a float:
    # that drops the noise of a scaled value (a Rigol's duty ratio times 100
    # printed 49.986999999999995) and leaves every other reading as it was
    # ("1000.0 Hz", "3.3 V"). The value in the reply is unrounded.
    shown = float("%.12g" % value) if isinstance(value, float) else value
    return _ok("%s %s" % (shown, unit), value)


def _json_safe(value):
    """``value`` with every NaN and infinity replaced by None.

    Python's encoder writes them as the bare words NaN and Infinity, which are
    not JSON: a browser's parser rejects the whole reply over one of them.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# hardware_service routing for the IO / bus / measurement roles.
#
# Every Tier-1 role now drives its device through hardware_service
# (POST :8080/invoke) via a Device proxy, the same single-owner path supply,
# battery and eload use. hardware_service owns/caches the driver per physical
# device and serializes access under a per-device lock, so concurrent :9000
# requests (e.g. parallel cargo tests through the Rust crate) can never
# interleave I/O on the same instrument.
#
# The catch for non-VISA devices: hardware_service's per-address lock keys on
# net_info["address"], but a LabJack T7 has no VISA address and is shared
# across GPIO/ADC/DAC/SPI/I2C (one LJM handle). So each net supplies an
# explicit `device_id` (see _physical_device_id) — a stable physical-device
# identity that is SHARED by every net/role on the same hardware. The cache
# still keeps a distinct driver instance per net; only the lock is shared.
#
# Each role maps to a uniquely-named create_device factory module (adc_hs,
# gpio_hs, …) so hardware_service's import-path search resolves it to the right
# role (the raw driver module names — labjack_t7, usb202 — are ambiguous across
# io.adc / io.dac / io.gpio).
# ---------------------------------------------------------------------------

_HS_FACTORY = {
    "adc": "adc_hs",
    "dac": "dac_hs",
    "gpio": "gpio_hs",
    "thermocouple": "thermocouple_hs",
    "watt-meter": "watt_hs",
    "energy-analyzer": "energy_hs",
    "spi": "spi_hs",
    "i2c": "i2c_hs",
    "arm": "arm_hs",
    "scope": "scope_hs",
    "scope-channel": "scope_hs",
    "hsm": "hsm_hs",
}


def _find_rec(netname, role, error_class):
    """Return the saved-net record for (netname, role) or raise error_class.

    Reads from the same source _resolve_role uses (Net.get_local_nets), so a
    single mock covers both the role resolution and the proxy build in tests.
    """
    for entry in Net.get_local_nets():
        if entry.get("name") == netname and entry.get("role") == role:
            return entry
    raise error_class("Net '%s' (role %s) not found." % (netname, role))


def _hw_proxy(netname, role, module_for_instrument, error_class, timeout=None):
    """Resolve a VISA net to a hardware_service Device proxy (POST :8080/invoke).

    Mirrors resolve_net_proxy's supply/battery flow (resolve record -> VISA
    address -> instrument->module). Used for eload and solar; the lock is
    hardware_service's per-VISA-address lock, the single-owner path
    supply/battery use.
    """
    rec = _find_rec(netname, role, error_class)
    address = _address_from_rec(rec)
    if not address:
        raise error_class("Net '%s' has no device address." % netname)

    instrument = rec.get("instrument") or ""
    device_name = module_for_instrument(instrument)
    if device_name is None:
        raise error_class(
            "Unsupported %s instrument '%s' for net '%s'." % (role, instrument, netname))
    net_info = {"name": netname, "address": address, "instrument": instrument}
    return Device(device_name, net_info, timeout=timeout)


def _proxy(netname, role, timeout=None):
    """Build a hardware_service Device proxy for a non-VISA (device_id) role."""
    rec = _find_rec(netname, role, DeviceError)
    net_info = _hardware_service_net_info(role, netname, rec)
    return Device(_HS_FACTORY[role], net_info, timeout=timeout)


# ---------------------------------------------------------------------------
# Per-role action handlers — handler(netname, role, action, params) -> result.
# Method calls mirror the existing cli/impl scripts so behavior is identical.
# ---------------------------------------------------------------------------

def _gpio(netname, role, action, params):
    # Blocking edge/level wait runs inside hardware_service under the LabJack's
    # shared device_id lock; the gpio_hs adapter normalizes the level and routes
    # LabJack-specific scan kwargs (matches the gpio dispatcher). The internal
    # box->hardware_service proxy timeout is sized past the caller-supplied wait
    # timeout so the device method (not the transport) decides when to give up;
    # with no wait timeout the proxy waits indefinitely, matching the old
    # unbounded `lager gpi --wait-for` behavior.
    if action == "wait_for_level":
        level = params.get("level")
        if level is None:
            raise KeyError("level")
        kwargs = {}
        if params.get("timeout") is not None:
            kwargs["timeout"] = _number(params, "timeout")
            if kwargs["timeout"] < 0:
                raise ValueError("timeout must not be negative")
        for key in ("scan_rate", "scans_per_read"):
            if params.get(key) is not None:
                count = _number(params, key)
                if count < 1 or count != int(count):
                    raise ValueError("%s must be a whole number of at least 1" % key)
                kwargs[key] = int(count)
        if params.get("poll_interval") is not None:
            kwargs["poll_interval"] = _number(params, "poll_interval")
            if kwargs["poll_interval"] < 0:
                raise ValueError("poll_interval must not be negative")
        wait_timeout = kwargs.get("timeout")
        # 24h stands in for "no timeout": Device(timeout=None) means "use the
        # 10s default", so an explicit huge budget is how we defer entirely to
        # the device-side wait (or the caller's own timeout + margin).
        proxy_timeout = float(wait_timeout) + 10.0 if wait_timeout else 86400.0
        dev = _proxy(netname, role, timeout=proxy_timeout)
        elapsed = float(dev.wait_for_level(level, **kwargs))
        return _ok("Reached level %s in %.4fs" % (level, elapsed), elapsed)

    dev = _proxy(netname, role)
    if action == "input":
        v = int(dev.input())
        return _ok("%s (%d)" % ("HIGH" if v else "LOW", v), v)
    if action == "output_high":
        dev.output(1)
        return _ok("Output set HIGH")
    if action == "output_low":
        dev.output(0)
        return _ok("Output set LOW")
    # Generic output with an explicit level (supports gpo's toggle/high/low).
    # The adapter resolves toggle (read+write) in one /invoke -> atomic.
    #
    # Note: the old :5000 exec path (cli/impl/measurement/gpio.py) had a
    # "hold" param that slept until Ctrl+C. That existed only because the pin's
    # drive was tied to the exec subprocess's lifetime: on exit the process
    # released its USB claim and (on FT232H) the pins tristated. It is
    # deliberately NOT ported here — hardware_service keeps the driver cached
    # and its USB handle open after this request returns, LabJack outputs
    # latch in hardware, and FT232HGPIO leaves the channel driven when it
    # releases it (and keeps a cache in /etc/lager/ftdi_gpio_cache.json for
    # the reopen after a power cycle). The level
    # therefore persists without any process being held alive; `lager gpo
    # --hold` is a documented no-op on the CLI side (cli/commands/measurement/
    # gpo.py). There is no hold-then-release-on-exit semantic anymore.
    if action == "output":
        level = params.get("level")
        if level is None:
            raise KeyError("level")
        v = int(dev.output(level))
        if str(level).strip().lower() == "toggle":
            return _ok("Toggled to %s" % ("HIGH" if v else "LOW"), v)
        return _ok("Output set %s" % ("HIGH" if v else "LOW"), v)
    raise UnknownAction(action)


def _adc(netname, role, action, params):
    if action != "read":
        raise UnknownAction(action)
    return _ok_read(float(_proxy(netname, role).input()), "V")


def _dac(netname, role, action, params):
    dev = _proxy(netname, role)
    if action == "set":
        v = _number(params, "value")
        dev.output(v)
        return _ok("Set to %.6f V" % v, v)
    if action == "read":
        return _ok_read(float(dev.input()), "V")
    raise UnknownAction(action)


def _thermocouple(netname, role, action, params):
    if action != "read":
        raise UnknownAction(action)
    return _ok_read(float(_proxy(netname, role).read()), "°C")


def _dmm(netname, role, action, params):
    # A bench DMM is a VISA instrument, so it goes through hardware_service
    # under the per-address lock like the e-load. measure() configures and
    # reads in one /invoke, so two callers cannot interleave a configure and
    # a read. The request is validated first so an unsupported function,
    # range or NPLC answers 400 without touching the meter.
    from lager.exceptions import DMMBackendError
    from lager.measurement.dmm import dispatcher as dmm
    from lager.measurement.dmm.dmm_net import PROXY_TIMEOUT_S, UNITS

    if action not in ("measure", "errors", "identify"):
        raise UnknownAction(action)
    rec = _find_rec(netname, "dmm", DMMBackendError)
    instrument = rec.get("instrument") or ""
    if action == "measure":
        function = params.get("function") or "dcv"
        kwargs = {key: params.get(key) for key in ("range", "nplc", "sensor")}
        dmm.validate(instrument, function, **kwargs)
    dev = _hw_proxy(netname, "dmm", dmm.module_for_instrument, DMMBackendError,
                    timeout=PROXY_TIMEOUT_S)

    if action == "identify":
        idn = str(dev.identify())
        return _ok(idn, idn)
    if action == "errors":
        errors = list(dev.errors())
        return _ok("; ".join(errors) if errors else "No errors", errors)

    value = dev.measure(function, **kwargs)
    unit = UNITS[function]
    if value is None:
        # Over range, or an open continuity/diode input. "value" is left out
        # rather than sent as the meter's 9.9E37 sentinel.
        result = _ok("OPEN" if function in ("cont", "diode") else "OVERLOAD")
        result.update(overload=True, unit=unit)
        return result
    result = _ok_read(float(value), unit)
    result.update(overload=False, unit=unit)
    return result


# How a ble-sniffer job of each kind is named in a message: plain, with its
# article, and at the start of a sentence.
_SNIFFER_JOB_NAMES = {
    "capture": ("capture", "a capture", "Capture"),
    "scan": ("scan", "a scan", "Scan"),
    "rssi": ("RSSI measurement", "an RSSI measurement", "RSSI measurement"),
}


def _ble_sniffer(netname, role, action, params):
    # A capture holds the sniffer for its whole duration, past hardware_
    # service's 30 s deadline, so "start" runs it as a background job of this
    # process (see lager.protocols.ble_sniffer.capture_jobs); the client polls
    # "job", may "stop" it, then downloads the file from OUTPUT_ROOT through
    # GET /download-file and deletes it. Files left there (--keep, a client
    # that went away) are pruned after a day. "scan" and "rssi" start a scan
    # or an RSSI measurement as the same kind of job; it has no file, and its
    # devices are in the finished job's result.
    from lager.exceptions import BleSnifferBackendError
    from lager.protocols.ble_sniffer import capture_jobs
    from lager.protocols.ble_sniffer import dispatcher as sniffers
    from lager.protocols.ble_sniffer.ble_sniffer_net import (
        OUTPUT_ROOT,
        BleSnifferBusyError,
        CaptureOptions,
        ScanOptions,
        default_capture_path,
        delete_capture,
        prune_captures,
        request_stop,
    )

    if action not in ("start", "scan", "rssi", "job", "stop", "status", "delete"):
        raise UnknownAction(action)
    if action == "delete":
        path = params.get("file")
        if not isinstance(path, str) or not path:
            raise ValueError("file (the capture path on the box) is required")
        try:
            deleted = delete_capture(path)
        except FileNotFoundError:
            return _ok(f"No capture at {path}", {"file": path, "deleted": False})
        return _ok(f"Deleted {deleted}", {"file": str(deleted), "deleted": True})
    if action == "job":
        job_id = params.get("job")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("job (the ID 'start' returned) is required")
        job = capture_jobs.get_job(job_id)
        if job is None:
            raise ValueError(f"No capture job {job_id} on this box; it may have restarted")
        info = job.to_dict()
        return _ok(f"{_SNIFFER_JOB_NAMES[job.kind][2]} {job_id} {info['state']}: "
                   f"{info['packets']} packet(s) in "
                   f"{info['elapsed']:.1f} of {info['duration']:g} s", info)

    rec = _find_rec(netname, "ble-sniffer", BleSnifferBackendError)
    driver = sniffers.make_driver(netname, rec)
    if action == "status":
        status = driver.status()
        latest = capture_jobs.latest_job(status["serial"])
        status["job"] = latest.to_dict() if latest is not None else None
        if not status["present"]:
            message = f"Sniffer {status['serial']} not found on USB"
        elif status["busy"]:
            # A capture from a script holds the lock with no job of this process.
            running = latest is not None and latest.state in ("starting", "running")
            message = (f"Sniffer on {status['port']}, busy with "
                       f"{_SNIFFER_JOB_NAMES[latest.kind if running else 'capture'][1]}")
        else:
            message = f"Sniffer on {status['port']}, idle"
        return _ok(message, status)
    if action == "stop":
        serial = driver.status()["serial"]
        if not request_stop(serial):
            return _ok(f"Sniffer {serial} has no capture, scan or RSSI measurement from "
                       f"the box API to stop", {"stopped": False, "file": None, "job": None})
        # The lock allows one run per sniffer, so the latest job is the one stopped.
        latest = capture_jobs.latest_job(serial)
        what = _SNIFFER_JOB_NAMES[latest.kind if latest is not None else "capture"][0]
        return _ok(f"Stopping the {what} on sniffer {serial}",
                   {"stopped": True,
                    "file": str(latest.file) if latest is not None and latest.file else None,
                    "job": latest.id if latest is not None else None})

    # Types are checked by validate(), so a wrong one is a 400, not a 500.
    if action in ("scan", "rssi"):
        scan = ScanOptions(duration=params.get("duration", 5.0 if action == "scan" else 10.0),
                           address=params.get("address") or None,
                           channels=params.get("channels"))
        scan.validate()
        try:
            job = capture_jobs.start_scan_job(netname, driver, scan, kind=action)
        except BleSnifferBusyError as e:
            raise DriverBusy(str(e)) from e
        return _ok(f"{_SNIFFER_JOB_NAMES[action][2]} {job.id} started for "
                   f"{scan.duration:g} s", job.to_dict())
    options = CaptureOptions(
        duration=params.get("duration", 10.0),
        follow=params.get("follow") or None,
        address_type=params.get("address_type") or None,
        follow_by_name=params.get("follow_by_name") or None,
        only_advertising=bool(params.get("only_advertising")),
        coded=bool(params.get("coded")),
        rssi_cut_off=params.get("rssi_cut_off"),
    )
    options.validate()
    prune_captures()
    try:
        job = capture_jobs.start_job(netname, driver, options,
                                     default_capture_path(OUTPUT_ROOT, netname))
    except BleSnifferBusyError as e:
        raise DriverBusy(str(e)) from e
    return _ok(f"Capture {job.id} started for {options.duration:g} s", job.to_dict())


_HSM_ACTIONS = ("info", "blink", "objects", "delete", "generate", "pubkey", "sign", "reset")


def _hsm_auth(params):
    """Login kwargs for a logged-in HSM action. The password is never logged or echoed."""
    password = params["password"]
    auth_key_id = int(params.get("auth_key_id", 1))
    if not isinstance(password, str) or not password:
        raise ValueError("A password is required for auth key %d" % auth_key_id)
    return {"auth_key_id": auth_key_id, "password": password}


def _hsm_call(fn, *args, **kwargs):
    """Call an hsm_hs method and drop hardware_service's wrapper text from its error."""
    try:
        return fn(*args, **kwargs)
    except DeviceError as e:
        text = str(e)
        for prefix in ("Function call failed (after retry): ", "Function call failed: "):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        raise LagerBackendError(text) from None


def _hsm(netname, role, action, params):
    # YubiHSM 2 via the hsm_hs adapter. Each call opens the device, logs in,
    # runs one operation and closes everything, under the device_id lock.
    from lager.security.hsm.yubihsm2 import ALGORITHMS, MECHANISMS, OBJECT_TYPES

    if action not in _HSM_ACTIONS:
        raise UnknownAction(action)

    def check(value, table, what):
        if value is not None and str(value).strip().lower() not in table:
            raise ValueError("Unknown %s '%s'. Valid: %s" % (what, value, ", ".join(table)))
        return value

    if action == "info":
        r = _hsm_call(_proxy(netname, role).info)
        return _ok("YubiHSM fw %s, serial %s, log %s/%s" % (
            r.get("firmware"), r.get("serial"), r.get("log_used"), r.get("log_size")), r)

    auth = _hsm_auth(params)

    if action == "blink":
        seconds = int(params.get("seconds", 5))
        _hsm_call(_proxy(netname, role, timeout=seconds + 15.0).blink, seconds, **auth)
        return _ok("Blinking for %d s" % seconds)

    if action == "objects":
        object_type = check(params.get("type"), OBJECT_TYPES, "object type")
        objects = _hsm_call(_proxy(netname, role).list_objects,
                            type=object_type, label=params.get("label"), **auth)
        return _ok("%d object(s)" % len(objects), objects)

    if action == "delete":
        object_id = int(params["object_id"])
        object_type = check(params.get("object_type") or "asymmetric-key",
                            OBJECT_TYPES, "object type")
        _hsm_call(_proxy(netname, role).delete_object, object_id, object_type, **auth)
        return _ok("Deleted %s 0x%04X" % (object_type, object_id))

    if action == "generate":
        algorithm = check(params["algorithm"], ALGORITHMS, "algorithm")
        # RSA generation can run for minutes, past hardware_service's
        # per-call deadline, which then restarts the service.
        if str(algorithm).strip().lower().startswith("rsa"):
            raise ValueError("RSA keys cannot be generated through the box API, because "
                             "generation can take minutes. Use a lager python script.")
        r = _hsm_call(_proxy(netname, role).generate_key,
                      int(params.get("object_id", 0)), algorithm,
                      params.get("label") or "", params.get("domains") or [1],
                      params.get("capabilities") or None, **auth)
        return _ok("Generated %s key 0x%04X" % (algorithm, int(r["id"])), r)

    if action == "pubkey":
        pem = _hsm_call(_proxy(netname, role).get_public_key, int(params["object_id"]), **auth)
        return _ok(pem, pem)

    if action == "sign":
        mechanism = check(params["mechanism"], MECHANISMS, "mechanism")
        signature = _hsm_call(_proxy(netname, role).sign,
                              int(params["object_id"]), params["data"], mechanism, **auth)
        return _ok("Signed with %s" % mechanism, {"signature": signature})

    # reset: the device reboots, and the driver waits up to 10 s for it.
    _hsm_call(_proxy(netname, role, timeout=60.0).reset, **auth)
    return _ok("Reset complete; the HSM has the factory login again")


def _watt_meter(netname, role, action, params):
    # "read"/"power" -> watts; "current"/"voltage" -> A/V (Joulescope/PPK2);
    # "all" -> {current, voltage, power}. The watt_hs adapter performs the timed
    # measurement in one /invoke under the device_id lock (shared with an
    # energy-analyzer net on the same Joulescope/PPK2); a power-only meter's
    # UnsupportedInstrumentError surfaces as a 502.
    if action not in ("read", "power", "current", "voltage", "all"):
        raise UnknownAction(action)
    duration = _number(params, "duration") if params.get("duration") else 0.1
    if duration <= 0:
        raise ValueError("duration must be greater than 0")
    # Widen the proxy timeout to cover the integration window (+margin).
    dev = _proxy(netname, role, timeout=duration + 15.0)
    r = dev.measure(action, duration)
    if action == "all":
        current = float(r["current"])
        voltage = float(r["voltage"])
        power = float(r["power"])
        msg = "I %.6f A, V %.3f V, P %.6f W (%gs)" % (
            current, voltage, power, duration)
        return _ok(msg, {
            "current": current, "voltage": voltage, "power": power,
            "duration_s": duration,
        })
    unit = {"read": "W", "power": "W", "current": "A", "voltage": "V"}[action]
    return _ok_read(float(r["value"]), unit)


def _eload(netname, role, action, params):
    # E-load is a VISA instrument: route through hardware_service (POST
    # :8080/invoke) so device access is serialized by hardware_service's
    # per-VISA-address lock and the pyvisa session is cached/owned there —
    # the same single-owner path supply/battery use. The composite driver
    # methods (apply_setpoint/read_setpoint/get_state_dict) make each action a
    # single /invoke, so a mode+setpoint transaction can't interleave with a
    # concurrent request on the same instrument.
    from lager.exceptions import ELoadBackendError
    dev = _hw_proxy(netname, "eload", helpers._eload_module_for_instrument,
                    ELoadBackendError)

    if action == "state":
        state = dev.get_state_dict()
        msg = "Mode %s, %s, V %.3f, I %.3f, P %.3f" % (
            state["mode"], {True: "Enabled", False: "Disabled"}.get(state["input_enabled"], "Unknown"),
            state["measured_voltage"], state["measured_current"],
            state["measured_power"])
        return _ok(msg, state)

    if action == "enable":
        dev.enable()
        return _ok("E-load '%s' input enabled" % netname)
    if action == "disable":
        dev.disable()
        return _ok("E-load '%s' input disabled" % netname)

    if action in ("range", "von") and dev.device_name != "gwinstek_pel3000":
        raise ELoadBackendError("E-load '%s' does not support setting %s." % (
            netname, {"range": "the current range", "von": "Von"}[action]))

    if action == "von":
        value = _number(params, "value") if params.get("value") is not None else None
        latch = params.get("latch")
        if value is not None and value < 0:
            raise ValueError("Von must be non-negative, got: %s V" % value)
        if value is None and latch is None:
            res = dev.read_von()
        else:
            res = dev.apply_von(value, None if latch is None else bool(latch))
        return _ok("Von %s V, latch %s" % (
            res["von"], {True: "on", False: "off"}.get(res["von_latch"], "unknown")), res)

    if action == "range":
        if params.get("value") is not None:
            res = dev.apply_current_range(str(params["value"]))
        else:
            res = dev.read_current_range()
        return _ok("Current range %s, CC setting %s A" % (
            res["current_range"], res["current_setting"]), res)

    if action not in ("cc", "cv", "cr", "cp"):
        raise UnknownAction(action)
    if params.get("value") is not None:
        res = dev.apply_setpoint(action, _number(params, "value"))
    else:
        res = dev.read_setpoint(action)
    return _ok(str(res), res)


def _solar(netname, role, action, params):
    # Solar simulation runs PV mode on an EA PSB supply — the same physical
    # VISA instrument a power-supply net can target — so it routes through
    # hardware_service (solar_hs adapter) under the per-VISA-address lock. A
    # solar net and a supply net on the same EA therefore serialize, exactly
    # like two supply requests would. Every action re-asserts PV mode via the
    # driver's enable() (matching the old dispatcher), and mode init can be
    # slow (settle retries), so the proxy timeout is widened well past the
    # 10s default.
    from lager.exceptions import SolarBackendError

    if action not in ("set", "stop", "irradiance", "mpp_current",
                      "mpp_voltage", "resistance", "temperature", "voc"):
        raise UnknownAction(action)

    value = params.get("value")
    if value is not None:
        value = _number(params, "value")
        if action == "irradiance":
            if value < 0:
                raise ValueError(
                    "Irradiance cannot be negative, got: %s W/m^2" % value)
            if value > 1500:
                raise ValueError(
                    "Irradiance too high (max 1500 W/m^2), got: %s W/m^2" % value)
        elif action == "resistance":
            if value <= 0:
                raise ValueError("Resistance must be positive, got: %s Ohm" % value)

    proxy_timeout = 90.0 if action in ("set", "stop") else 60.0
    dev = _hw_proxy(netname, "solar", helpers._solar_module_for_instrument,
                    SolarBackendError, timeout=proxy_timeout)

    if action == "set":
        dev.set_mode()
        return _ok("Solar simulator '%s' initialized and started in PV "
                   "simulation mode" % netname)
    if action == "stop":
        dev.stop_mode()
        return _ok("Solar simulator '%s' stopped" % netname)

    if action in ("irradiance", "resistance"):
        text = str(dev.irradiance(value) if action == "irradiance"
                   else dev.resistance(value))
    else:
        text = str(getattr(dev, action)())

    # Reads come back as the driver's display strings ("1.234 A", "25.0°C",
    # "4.00", "n/a"); surface a numeric value alongside when parseable.
    import re as _re
    m = _re.match(r"^\s*(-?\d+(?:\.\d+)?)", text)
    return _ok(text, float(m.group(1)) if m else text)


def _spi(netname, role, action, params):
    # SPI bus transactions run inside hardware_service (spi_hs adapter) under the
    # bus device's shared device_id lock, so a full transfer can't interleave
    # with another request on the same device. Config persistence stays box-side
    # (a saved_nets.json write); the effective config is then applied to the
    # hardware_service-owned driver. Returned `value` is the raw word list; the
    # CLI formats it (hex/bytes/json + word size).
    spi_disp = importlib.import_module("lager.protocols.spi.dispatcher")
    dev = _proxy(netname, role)

    if action == "config":
        cfg = {}
        for key in ("mode", "bit_order", "frequency_hz", "word_size",
                    "cs_active", "cs_mode"):
            if params.get(key) is not None:
                cfg[key] = params[key]
        if cfg.get("frequency_hz") is not None and int(cfg["frequency_hz"]) <= 0:
            raise ValueError("Invalid SPI frequency: %sHz" % cfg["frequency_hz"])
        # Apply to the live driver, persist explicit overrides, read back effective.
        _cfg_result = dev.config(cfg)
        warnings = list((_cfg_result or {}).get("warnings") or [])
        if cfg:
            spi_disp._persist_params(netname, **cfg)
        rec = spi_disp.helpers.find_saved_net(netname, spi_disp.SPIBackendError)
        effective = spi_disp._get_spi_params(rec)
        # Report the achieved clock, not the request. A U3's clock is a coarse
        # delay count, so a request is rounded down or clamped; echoing it back
        # told the user they had a bus they did not have. Shared with the
        # in-process dispatcher so the two cannot drift.
        # getattr, not a direct call: this module is resolved at run time with
        # importlib, so a dispatcher without the helper -- a partially upgraded
        # box, or a stubbed module under test -- must degrade to reporting the
        # request rather than raising out of the whole config command.
        _achieved_fn = getattr(spi_disp, "achieved_frequency_hz", None)
        achieved = (_achieved_fn(rec, effective["frequency_hz"])
                    if _achieved_fn else effective["frequency_hz"])
        freq_note = "freq=%sHz" % achieved
        # Name a request only when one was actually made. _get_spi_params
        # fills in a 1 MHz default for a net that stored no frequency, and a
        # U3 cannot reach it -- so an unconfigured U3 net reported
        # "(requested 1000000Hz)" for a request nobody had made.
        asked = (rec.get("params") or {}).get("frequency_hz")
        if asked is not None and achieved != asked:
            freq_note += " (requested %sHz)" % asked
        msg = ("SPI configured: mode=%s, %s, word_size=%s, "
               "bit_order=%s, cs_active=%s, cs_mode=%s" % (
                   effective["mode"], freq_note,
                   effective["word_size"], effective["bit_order"],
                   effective["cs_active"], effective["cs_mode"]))
        effective = dict(effective, achieved_frequency_hz=achieved)
        return _ok(msg, effective, warnings)

    if action not in ("transfer", "read", "write", "read_write"):
        raise UnknownAction(action)
    overrides = params.get("overrides") or None
    fill = int(params.get("fill", 0xFF))
    keep_cs = bool(params.get("keep_cs", False))
    if action == "read":
        out = dev.read(int(params["n_words"]), fill, keep_cs, overrides)
    elif action in ("write", "read_write"):
        # Full-duplex transfer of exactly the supplied words.
        out = dev.read_write([int(b) for b in (params.get("data") or [])],
                             keep_cs, overrides)
    else:
        # transfer: pad/truncate data to n_words with fill (default 0xFF)
        out = dev.transfer([int(b) for b in (params.get("data") or [])],
                           params.get("n_words"), fill, keep_cs, overrides)
    words = [int(w) for w in out["words"]]
    res = _ok(" ".join("%02X" % w for w in words) or "(no data)", words)
    res["word_size"] = int(out["word_size"])
    return res


def _i2c(netname, role, action, params):
    # I2C transactions run inside hardware_service (i2c_hs adapter) under the bus
    # device's shared device_id lock. Config persistence stays box-side; the
    # effective config is applied to the hardware_service-owned driver.
    i2c_disp = importlib.import_module("lager.protocols.i2c.dispatcher")
    dev = _proxy(netname, role)

    if action == "config":
        freq = params.get("frequency_hz")
        pull_ups = params.get("pull_ups")
        if freq is not None and int(freq) <= 0:
            raise ValueError("Invalid I2C frequency: %sHz" % freq)
        rec = i2c_disp.helpers.find_saved_net(netname, i2c_disp.I2CBackendError)
        stored = rec.get("params", {})
        eff_freq = freq if freq is not None else stored.get("frequency_hz", 100_000)
        eff_pull_ups = pull_ups if pull_ups is not None else stored.get("pull_ups", False)
        _cfg_result = dev.config(eff_freq, eff_pull_ups)
        warnings = list((_cfg_result or {}).get("warnings") or [])
        persist = {}
        if freq is not None:
            persist["frequency_hz"] = freq
        if pull_ups is not None:
            persist["pull_ups"] = pull_ups
        if persist:
            i2c_disp._persist_params(netname, **persist)
        i2c_rec = i2c_disp.helpers.find_saved_net(netname, i2c_disp.I2CBackendError)
        _achieved_fn = getattr(i2c_disp, "achieved_frequency_hz", None)
        achieved = _achieved_fn(i2c_rec, eff_freq) if _achieved_fn else eff_freq
        freq_note = "freq=%sHz" % achieved
        # `eff_freq` carries a 100 kHz default for a net that stored no
        # frequency, and a U3 rounds that to a reachable delay count -- so an
        # unconfigured net reported a request nobody made. Name a request only
        # when the command carried one or the net stored one.
        asked = freq if freq is not None else stored.get("frequency_hz")
        if asked is not None and achieved != asked:
            freq_note += " (requested %sHz)" % asked
        # A U3 has no controllable pull-ups; reporting on/off states a bus
        # condition the driver cannot set and the user must supply externally.
        _is_ud = getattr(i2c_disp, "is_ud_net", None)
        if _is_ud and _is_ud(i2c_rec):
            pull_note = "pull_ups=n/a (external resistors required)"
        else:
            pull_note = "pull_ups=%s" % ("on" if eff_pull_ups else "off")
        return _ok(
            "I2C configured: %s, %s" % (freq_note, pull_note),
            {"frequency_hz": eff_freq, "achieved_frequency_hz": achieved,
             "pull_ups": bool(eff_pull_ups)},
            warnings)

    if action not in ("scan", "read", "write", "transfer"):
        raise UnknownAction(action)
    overrides = params.get("overrides") or None
    if action == "scan":
        found = [int(a) for a in dev.scan(
            params.get("start_addr"), params.get("end_addr"), overrides)]
        if found:
            msg = "Found %d device(s): %s" % (
                len(found), ", ".join("0x%02x" % a for a in found))
        else:
            msg = "No devices found"
        return _ok(msg, found)
    if action == "read":
        result = [int(b) for b in dev.read(
            int(params["address"]), int(params["num_bytes"]), overrides)]
        return _ok(" ".join("%02X" % b for b in result) or "(no data)", result)
    if action == "write":
        data = [int(b) for b in (params.get("data") or [])]
        dev.write(int(params["address"]), data, overrides)
        return _ok("Wrote %d byte(s) to 0x%02x" % (len(data), int(params["address"])))
    # transfer: write then read in one transaction (repeated start)
    data = [int(b) for b in (params.get("data") or [])]
    result = [int(b) for b in dev.write_read(
        int(params["address"]), data, int(params["num_bytes"]), overrides)]
    return _ok(" ".join("%02X" % b for b in result) or "(no data)", result)


def _energy_analyzer(netname, role, action, params):
    # Joulescope JS220 / Nordic PPK2 via the energy_hs adapter, run inside
    # hardware_service under the device's shared device_id lock (SAME id as a
    # watt-meter net on the same physical unit, so the two serialize). A
    # measurement must finish before the next starts on the same device.
    if action not in ("read_stats", "read_energy"):
        raise UnknownAction(action)
    default = 10.0 if action == "read_energy" else 1.0
    duration = _number(params, "duration") if params.get("duration") else default
    # Clamp to the box's safe measurement window (matches the old :5000 path's
    # 120s CLI budget). Direct :9000 callers (CLI/Rust crate) are not proxied
    # through Nginx, so long-held requests are fine; the control plane's
    # dashboard path clamps itself to 30s to stay under Nginx's 60s
    # proxy_read_timeout.
    duration = max(0.1, min(duration, 120.0))
    dev = _proxy(netname, role, timeout=duration + 15.0)
    r = dev.measure(action, duration)
    if action == "read_energy":
        msg = "%.4f J (%.4f C) over %.1f s" % (
            float(r.get("energy_j") or 0), float(r.get("charge_c") or 0),
            float(r.get("duration_s") or duration))
    else:
        c = r.get("current") or {}
        v = r.get("voltage") or {}
        p = r.get("power") or {}
        msg = "I %.6f A, V %.3f V, P %.6f W (mean over %.1f s)" % (
            float(c.get("mean") or 0), float(v.get("mean") or 0),
            float(p.get("mean") or 0), duration)
    return _ok(msg, r)


def _arm(netname, role, action, params):
    # Dexarm robot arm via the arm_hs adapter: hardware_service owns the
    # serial handle (opened once, cached) and serializes every call under the
    # arm's device_id lock, so two concurrent commands can't interleave
    # G-code. Moves block on the box until the arm reaches the target, so the
    # internal proxy timeout is widened past the caller's move timeout.
    if action == "position":
        # Past Device's 10 s default: the driver tries M114 three times at 3 s
        # each, and its own error is more useful than a transport timeout.
        pos = _proxy(netname, role, timeout=20.0).position()
        return _ok("X: %s Y: %s Z: %s" % tuple(pos), [float(v) for v in pos])

    if action in ("move", "move_by"):
        # Refused here, before any device call: a wait past the cap would
        # outlive hardware_service's 30 s call deadline, which restarts the
        # service and every instrument on it (see arm_hs.MAX_MOVE_TIMEOUT_S).
        # An explicit 0 is a value to refuse, not a request for the default.
        timeout = params.get("timeout")
        timeout = validate_move_timeout(15.0 if timeout is None else timeout)
        dev = _proxy(netname, role, timeout=timeout + 15.0)
        if action == "move":
            for key in ("x", "y", "z"):
                if params.get(key) is None:
                    raise KeyError(key)
            pos = dev.move(_number(params, "x"), _number(params, "y"),
                           _number(params, "z"), timeout=timeout)
        else:
            pos = dev.move_by(*(_number(params, key) if params.get(key) is not None
                                else 0.0 for key in ("dx", "dy", "dz")),
                              timeout=timeout)
        return _ok("X: %s Y: %s Z: %s" % tuple(pos), [float(v) for v in pos])

    dev = _proxy(netname, role, timeout=30.0)
    if action == "go_home":
        dev.go_home()
        return _ok("Arm at home position (X0 Y300 Z0)")
    if action == "enable_motor":
        dev.enable_motor()
        return _ok("Arm motors enabled")
    if action == "disable_motor":
        dev.disable_motor()
        return _ok("Arm motors disabled")
    if action == "read_and_save_position":
        pos = dev.read_and_save_position()
        return _ok("Saved position X: %s Y: %s Z: %s" % tuple(pos),
                   [float(v) for v in pos])
    if action == "get_acceleration":
        p, t, r = dev.get_acceleration()
        return _ok("Acceleration (M204): print=%g travel=%g retract=%g" % (p, t, r),
                   {"acceleration": p, "travel_acceleration": t,
                    "retract_acceleration": r})
    if action == "set_acceleration":
        acceleration = params.get("acceleration")
        travel = params.get("travel_acceleration")
        if acceleration is None:
            raise KeyError("acceleration")
        if travel is None:
            raise KeyError("travel_acceleration")
        # Omitted: the arm keeps its current retract value.
        retract = params.get("retract_acceleration")
        p, t, r = dev.set_acceleration(
            int(acceleration), int(travel),
            retract_acceleration=None if retract is None else int(retract))
        # The values are the arm's own readback, not an echo of the request.
        return _ok("Acceleration set (M204): print=%g travel=%g retract=%g" % (p, t, r),
                   {"acceleration": p, "travel_acceleration": t,
                    "retract_acceleration": r})
    raise UnknownAction(action)


def _webcam_box_ip(params):
    """Resolve the IP viewers should use in stream URLs: an explicit
    params['box_ip'] wins, else the host the caller reached us at."""
    box_ip = params.get("box_ip")
    if box_ip:
        return str(box_ip)
    host = request.host or "localhost"
    return host.rsplit(":", 1)[0]


# How long the box waits on a net's streamer. A full-resolution still closes
# and reopens the camera twice, and the streamer itself gives that 20 s.
_WEBCAM_HTTP_TIMEOUT = 8
_WEBCAM_STILL_TIMEOUT = 30


def _webcam_stream_base(webcam_svc, netname, box_ip):
    """The loopback URL of the net's running streamer, or DeviceError."""
    info = webcam_svc.get_stream_info(netname, box_ip)
    if not info:
        raise DeviceError(
            "No active stream for net '%s' — start it first" % netname)
    return "http://%s:%s" % (webcam_svc.stream_host(), info["port"])


def _webcam_json(method, url, body=None):
    """(status, JSON object) of one request to a streamer, or DeviceError."""
    import requests

    try:
        resp = requests.request(method, url, json=body, timeout=_WEBCAM_HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise DeviceError("The stream did not answer: %s" % e) from e
    try:
        data = resp.json()
    except ValueError:
        data = None
    return resp.status_code, data if isinstance(data, dict) else {}


def _webcam_stream_detail(base):
    """What the streamer says about its picture, or None if it does not say.

    The zoom, the center and region on screen, the orientation, the
    picture's size, the capture mode and the modes the camera offers, the
    mode a full-resolution still is taken in, whether the camera is open,
    the measured frame rate and the age of the newest frame. None for a
    stream that predates /api/view, so a status still answers for it.
    """
    from lager.automation.webcam import controls

    try:
        status, view = _webcam_json("GET", base + "/api/view")
        if status != 200:
            return None
        _status, info = _webcam_json("GET", base + "/api/info")
        _status, modes = _webcam_json("GET", base + "/api/modes")
    except DeviceError:
        return None
    detail = {key: view.get(key) for key in (
        "zoom", "x", "y", "rotate", "flip_h", "flip_v", "region", "width", "height")}
    detail.update({key: info.get(key) for key in (
        "model", "fps", "frame_age", "capturing", "camera_access", "mode", "mode_error")})
    detail["modes"] = modes.get("modes") or []
    mode = detail["mode"]
    detail["full_res"] = (controls.largest_mode(detail["modes"], like=mode)
                          if isinstance(mode, dict) else None)
    return detail


def _webcam_older_stream(netname, lacks):
    """The error for a stream whose streamer predates what was asked of it.

    A stream keeps the streamer it was started with, so one started before
    a box update has to be started again to get the new one.
    """
    return DeviceError(
        "The stream for net '%s' was started by an older box version that has "
        "no %s — stop it and start it again" % (netname, lacks))


def _webcam(netname, role, action, params):
    # In-process: WebcamService already manages its own stream subprocesses
    # and state file, so there is no device handle to cache or lock.
    from lager.automation import webcam as webcam_svc
    from lager.devices.video_id import resolve_video_device

    box_ip = _webcam_box_ip(params)
    if action == "start":
        rec = _find_rec(netname, role, DeviceError)
        video_device = rec.get("pin")
        if not video_device:
            raise ValueError(
                "Net '%s' does not have a video device configured." % netname)
        video_device = str(video_device)
        if not video_device.startswith("/dev/"):
            video_device = "/dev/" + video_device
        try:
            if os.environ.get("LAGER_HOSTLINK") != "1":
                video_device = resolve_video_device(rec.get("address"), video_device)
            # Else the host agent finds the camera from the saved net.
            result = webcam_svc.start_stream(
                netname, video_device,
                box_ip,
                # Which surface asked, and who it says asked. The CLI is the
                # historical caller, so it stays the default when a client
                # predates the field.
                source=params.get("source") or "cli",
                started_by=params.get("started_by"))
        except RuntimeError as e:
            raise DeviceError(str(e))
        msg = ("Stream already running at %s" if result.get("already_running")
               else "Stream started at %s") % result["url"]
        return _ok(msg, {
            "url": result["url"],
            "port": result["port"],
            "already_running": bool(result.get("already_running", False)),
        })

    if action == "stop":
        stopped = bool(webcam_svc.stop_stream(netname))
        msg = "Stream stopped" if stopped else "Stream not running"
        return _ok(msg, {"stopped": stopped})

    if action in ("url", "status"):
        info = webcam_svc.get_stream_info(netname, box_ip)
        if not info:
            return _ok("No active stream for net '%s'" % netname,
                       {"running": False})
        value = {
            "running": True,
            "url": info["url"],
            "port": info["port"],
            "video_device": info["video_device"],
            "source": info.get("source"),
            "started_by": info.get("started_by"),
        }
        if params.get("detail"):
            # Asked for by `lager webcam NET status`, not by a URL listing:
            # it costs three requests to the streamer.
            value["stream"] = _webcam_stream_detail(
                "http://%s:%s" % (webcam_svc.stream_host(), info["port"]))
        return _ok("Streaming at %s" % info["url"], value)

    if action == "view":
        # Read the stream's zoom, pan and orientation, or with any field of
        # controls.VIEW_FIELDS change them in one step. Every param but
        # box_ip, which each webcam call carries, goes to the streamer. It
        # refuses a field it does not know.
        base = _webcam_stream_base(webcam_svc, netname, box_ip)
        fields = {k: v for k, v in params.items() if k != "box_ip"}
        if fields:
            status, view = _webcam_json("POST", base + "/api/view/set", fields)
        else:
            status, view = _webcam_json("GET", base + "/api/view")
        if status == 400:
            raise ValueError(view.get("error") or "the stream refused that view")
        if status == 404:
            raise _webcam_older_stream(netname, "view control")
        if status != 200:
            raise DeviceError("View request failed: %s" % (
                view.get("error") or "streamer answered %s" % status))
        for key in ("success", "seq"):
            view.pop(key, None)
        text = "Zoom %sx, center %s,%s" % (view.get("zoom"), view.get("x"), view.get("y"))
        if view.get("clamped"):
            text += " (clamped: %s)" % ", ".join(view["clamped"])
        return _ok(text, view)

    if action == "snapshot":
        # One frame, fetched over loopback from the streamer and returned
        # inline, so the caller needs nothing but this endpoint — the
        # streamer's own port may not be reachable from where they sit.
        # ``frame`` describes it: its size, the region of the picture it
        # shows, the frame's number and age (None from an older stream).
        import base64
        import json
        from urllib.parse import urlencode

        import requests
        from lager.automation.webcam import controls

        query = controls.still_query(
            region=controls.still_region(
                params.get("region"), params.get("center"), params.get("zoom")),
            max_size=params.get("max_size"),
            **{name: bool(params.get(name)) for name in controls.STILL_FLAGS})
        url = "%s/snapshot/%s" % (_webcam_stream_base(webcam_svc, netname, box_ip), netname)
        if query:
            url += "?" + urlencode(query)
        try:
            resp = requests.get(url, timeout=(_WEBCAM_STILL_TIMEOUT if "full_res" in query
                                              else _WEBCAM_HTTP_TIMEOUT))
        except requests.RequestException as e:
            raise DeviceError("Snapshot request failed: %s" % e)
        if resp.status_code != 200:
            reason = resp.content.decode("utf-8", "replace").strip()
            if resp.status_code == 400:
                raise ValueError(reason or "the stream refused that snapshot")
            raise DeviceError("Snapshot failed: streamer answered %s%s" % (
                resp.status_code, " (%s)" % reason if reason else ""))
        try:
            frame = json.loads(resp.headers.get("X-Lager-Frame"))
        except (TypeError, ValueError):
            frame = None
        if not isinstance(frame, dict):
            frame = None
            if controls.needs_still_support(query):
                raise _webcam_older_stream(netname, "snapshot options")
        return _ok("Snapshot captured", {
            "jpeg_base64": base64.b64encode(resp.content).decode(),
            "bytes": len(resp.content),
            "frame": frame,
        })

    if action == "record":
        # A short video of what the stream shows, returned inline as a
        # snapshot is. The streamer answers when the recording is over, so
        # the wait is as long as the recording.
        import base64
        import json
        from urllib.parse import urlencode

        import requests
        from lager.automation.webcam import controls

        duration = params.get("duration")
        if duration is None:
            raise ValueError("duration is required, in seconds")
        query = controls.record_query(duration, params.get("fps"), params.get("max_size"))
        url = "%s/record/%s?%s" % (
            _webcam_stream_base(webcam_svc, netname, box_ip), netname, urlencode(query))
        try:
            resp = requests.get(url, timeout=float(query["duration"]) + controls.RECORD_WAIT_S)
        except requests.RequestException as e:
            raise DeviceError("Recording request failed: %s" % e) from e
        if resp.status_code == 404:
            raise _webcam_older_stream(netname, "recording")
        if resp.status_code != 200:
            reason = resp.content.decode("utf-8", "replace").strip()
            if resp.status_code == 400:
                raise ValueError(reason or "the stream refused that recording")
            raise DeviceError("Recording failed: streamer answered %s%s" % (
                resp.status_code, " (%s)" % reason if reason else ""))
        try:
            video = json.loads(resp.headers.get("X-Lager-Video"))
        except (TypeError, ValueError):
            video = None
        if not isinstance(video, dict):
            raise DeviceError("Recording failed: the streamer did not describe the video")
        return _ok("Recorded %s s" % video.get("duration_s"), {
            "mp4_base64": base64.b64encode(resp.content).decode(),
            "bytes": len(resp.content),
            "video": video,
        })

    raise UnknownAction(action)


def _audio(netname, role, action, params):
    # In-process, like the webcam: arecord owns the sound card for the length
    # of one capture and there is no device handle to cache. It also keeps a
    # capture off hardware_service, whose 30 s invoke deadline would treat a
    # long listen as a wedged driver and restart the service.
    import base64
    import io

    from lager.automation.audio import capture, service

    def pick(key, default=None):
        value = params.get(key)
        return default if value is None else value

    def threshold():
        return dict(threshold_dbfs=params.get("threshold_dbfs"),
                    baseline_dbfs=params.get("baseline_dbfs"),
                    margin_db=params.get("margin_db"))

    rec = _find_rec(netname, role, DeviceError)
    band = params.get("band")

    if action == "level":
        result = service.level(rec, pick("duration", 1.0), band)
        text = "RMS %.1f dBFS, peak %.1f dBFS" % (result["rms_dbfs"], result["peak_dbfs"])
        if "band_dbfs" in result:
            text += ", %g-%g Hz %.1f dBFS" % (band[0], band[1], result["band_dbfs"])
        if result["dominant_hz"] is not None:
            text += ", dominant %.0f Hz" % result["dominant_hz"]
        return _ok(text, result)

    if action == "noise-floor":
        result = service.noise_floor(rec, pick("duration", 1.0), band)
        return _ok("Noise floor %.1f dBFS" % result["level_dbfs"], result)

    if action == "detect":
        result = service.detect(rec, pick("duration", 1.0), band, **threshold())
        verdict = "Sound present" if result["present"] else "No sound"
        return _ok("%s: %.1f dBFS against a %.1f dBFS threshold"
                   % (verdict, result["level_dbfs"], result["threshold_dbfs"]), result)

    if action in ("wait-for-sound", "wait-for-silence"):
        wait = (service.wait_for_sound if action == "wait-for-sound"
                else service.wait_for_silence)
        result = wait(rec, pick("timeout", 5.0), band, **threshold())
        what = "sound" if action == "wait-for-sound" else "silence"
        if result["met"]:
            return _ok("Heard %s after %.2f s" % (what, result["after_s"]), result)
        return _ok("No %s within the timeout" % what, result)

    if action == "spectrum":
        result = service.spectrum(rec, pick("duration", 3.0), band, pick("peaks", 10))
        lines = ["%10.1f Hz %7.1f dBFS %6.1f dB over noise"
                 % (p["hz"], p["dbfs"], p["over_noise_db"]) for p in result["peaks"]]
        return _ok("\n".join(lines) or "No tone stands out of the noise", result)

    if action == "spectrogram":
        result = service.spectrogram(rec, pick("duration", 3.0), band)
        png = result.pop("png")
        return _ok("Recorded %.1f s" % result["duration_s"], {
            "png_base64": base64.b64encode(png).decode(),
            "bytes": len(png),
            **result,
        })

    if action == "record":
        result = service.record(rec, pick("duration", 3.0))
        out = io.BytesIO()
        capture.write_wav(out, result["samples"])
        wav = out.getvalue()
        return _ok("Recorded %.1f s" % result["duration_s"], {
            "wav_base64": base64.b64encode(wav).decode(),
            "bytes": len(wav),
            "duration_s": result["duration_s"],
            "sample_rate": result["sample_rate"],
            "card": result["card"],
        })

    raise UnknownAction(action)


def _router(netname, role, action, params):
    # MikroTik router via its REST API — a pure `requests` client, so it runs
    # in-process (no device caching or locking needed; the router serializes
    # its own configuration changes).
    from lager.nets.constants import NetType

    router = Net.get_from_saved_json(netname, NetType.Router)
    if router is None:
        raise DeviceError("Router net '%s' could not be loaded" % netname)

    def _kwargs(*exclude):
        return {k: v for k, v in params.items() if k not in exclude}

    try:
        # -- Read-only / system --
        if action == "connect":
            result = router.connect()
        elif action == "system_info":
            result = router.get_system_info()
        elif action == "interfaces":
            result = router.get_interfaces()
        elif action == "wireless_interfaces":
            result = router.get_wireless_interfaces()
        elif action == "wireless_clients":
            result = router.get_wireless_clients()
        elif action == "dhcp_leases":
            result = router.get_dhcp_leases()
        elif action == "security_profiles":
            result = router.get_security_profiles()
        elif action == "access_list":
            result = router.get_access_list()

        # -- System actions --
        elif action == "reboot":
            result = router.reboot()
        elif action == "wait_for_ready":
            result = {"ready": router.wait_for_ready(
                timeout=params.get("timeout", 120))}

        # -- Interface control --
        elif action == "set_interface_disabled":
            result = router.set_interface_disabled(
                params["interface"], params["disabled"])
        elif action == "enable_interface":
            router.enable_interface(params["interface"])
            result = {"interface": params["interface"], "disabled": False}
        elif action == "disable_interface":
            router.disable_interface(params["interface"])
            result = {"interface": params["interface"], "disabled": True}
        elif action == "wait_for_wireless_ready":
            result = {"ready": router.wait_for_wireless_ready(
                params["interface"], timeout=params.get("timeout", 30))}

        # -- Wireless configuration --
        elif action == "set_wireless_ssid":
            result = router.set_wireless_ssid(params["interface"], params["ssid"])
        elif action == "configure_wireless":
            result = router.configure_wireless(
                params["interface"], **(params.get("kwargs") or {}))

        # -- Security profiles --
        elif action == "create_security_profile":
            result = router.create_security_profile(
                name=params["name"],
                mode=params.get("mode", "dynamic-keys"),
                authentication_types=params.get("authentication_types", "wpa2-psk"),
                unicast_ciphers=params.get("unicast_ciphers", "aes-ccm"),
                wpa2_pre_shared_key=params.get("wpa2_pre_shared_key", ""),
                wpa_pre_shared_key=params.get("wpa_pre_shared_key", ""),
            )
        elif action == "create_open_security_profile":
            result = router.create_open_security_profile(params.get("name", "open"))
        elif action == "update_security_profile_password":
            result = {"updated": router.update_security_profile_password(
                params["name"], params["new_password"])}
        elif action == "delete_security_profile":
            result = {"deleted": router.delete_security_profile(params["name"])}

        # -- DHCP --
        elif action == "enable_dhcp":
            router.enable_dhcp()
            result = {"dhcp": "enabled"}
        elif action == "disable_dhcp":
            router.disable_dhcp()
            result = {"dhcp": "disabled"}
        elif action == "set_dhcp_lease_time":
            router.set_dhcp_lease_time(params.get("lease_time", "10m"))
            result = {"lease_time": params.get("lease_time", "10m")}

        # -- Bandwidth limits --
        elif action == "add_bandwidth_limit":
            result = router.add_bandwidth_limit(
                target=params["target"],
                max_limit=params["max_limit"],
                name=params.get("name"),
            )
        elif action == "remove_bandwidth_limits":
            router.remove_bandwidth_limits()
            result = {"removed": True}

        # -- Firewall --
        elif action == "add_firewall_rule":
            result = router.add_firewall_rule(
                chain=params.get("chain", "forward"),
                action=params.get("rule_action", "drop"),
                **_kwargs("chain", "rule_action"),
            )
        elif action == "remove_firewall_rules":
            router.remove_firewall_rules()
            result = {"removed": True}
        elif action == "block_internet":
            router.block_internet()
            result = {"blocked": "internet"}
        elif action == "block_dns":
            router.block_dns()
            result = {"blocked": "dns"}
        elif action == "block_port":
            router.block_port(params["port"], params.get("protocol", "tcp"))
            result = {"blocked": "%s/%s" % (params.get("protocol", "tcp"),
                                            params["port"])}

        # -- Access list --
        elif action == "add_access_list_entry":
            result = router.add_access_list_entry(
                mac_address=params["mac_address"],
                authentication=params.get("authentication", True),
                interface=params.get("interface", ""),
                signal_range=params.get("signal_range", ""),
            )
        elif action == "remove_access_list_entry":
            router.remove_access_list_entry(params["mac_address"])
            result = {"removed": params["mac_address"]}
        elif action == "clear_access_list":
            router.clear_access_list()
            result = {"cleared": True}

        # -- Test reset --
        elif action == "reset_to_defaults":
            router.reset_to_defaults(
                baseline_ssid=params.get("baseline_ssid"),
                baseline_pass=params.get("baseline_pass"),
                wireless_interfaces=params.get("wireless_interfaces"),
            )
            result = {"reset": True}

        # -- Raw API --
        elif action == "run":
            result = router.run(params.get("path", ""),
                                params=params.get("params"))

        else:
            raise UnknownAction(action)
    except (UnknownAction, KeyError, ValueError):
        raise
    except (ConnectionFailed, DeviceError, LagerBackendError):
        raise
    except Exception as e:
        # requests transport errors, MikroTik API errors -> 502 hardware error
        raise DeviceError(str(e))

    return _ok("router %s ok" % action, result)


def _is_not_ready(exc):
    """Is this /invoke error a driver's "not ready yet" sentence?

    hardware_service marks those with ``error_type: not-ready`` rather than
    prefixing them as a failed call.
    """
    payload = getattr(exc, 'payload', None)
    return isinstance(payload, dict) and payload.get('error_type') == 'not-ready'


# role string -> handler. Keep aligned with mcp/data/api_reference.py and the
# control-plane allowlist (NET_PYTHON_ACTIONS / NET_COMMAND_ROUTES).
def _scope(netname, role, action, params):
    """Oscilloscope actions, for both PicoScope and Rigol nets.

    Replaces the `lager python`-exec path (`cli/impl/measurement/scope.py`),
    which for a PicoScope printed "Measurements are not supported" and
    redirected scale/timebase/probe/coupling to a Rigol-only code path. The
    driver behind `scope_hs` now implements all of it for both instruments, so
    the action names below are the CLI's existing ones with real behavior
    underneath.

    Measurement values may legitimately be absent -- a period needs two full
    cycles on screen -- so those come back as a message with no `value` rather
    than as an error or a zero.

    Takes both scope roles. A scope net is the instrument and a scope-channel
    net is one of its channels, and the gate below is deliberately one-sided:
    see _refuse_channel_action_on_the_instrument.
    """
    _refuse_channel_action_on_the_instrument(netname, role, action, params)
    dev = _proxy(netname, role, timeout=30.0)

    if action == "enable_net":
        dev.enable_channel()
        return _ok("Enabled %s" % netname)
    if action == "disable_net":
        dev.disable_channel()
        return _ok("Disabled %s" % netname)
    if action == "get_net_enabled":
        # Read-back for this net's channel. The web UI needs it because it
        # renders every channel at once and used to *assume* the initial
        # state (first channel on, rest off) without ever applying it. When
        # the device disagreed, the UI showed a channel as on while captures
        # were empty and measurements failed with "channel X is not
        # enabled" -- the display contradicting the hardware, with no way to
        # tell which was right.
        enabled = bool(dev.is_channel_enabled())
        return _ok("%s is %s" % (netname, "enabled" if enabled else "disabled"),
                   enabled)
    if action == "start_capture":
        dev.run()
        return _ok("Acquisition running")
    if action == "start_single":
        dev.single()
        return _ok("Armed for a single acquisition")
    if action == "stop_capture":
        dev.stop()
        return _ok("Acquisition stopped")
    if action == "force_trigger":
        dev.trigger_force()
        return _ok("Triggered")
    if action == "autoscale":
        dev.autoscale()
        return _ok("Autoscale complete")

    if action == "set_scale":
        volts_per_div = _number(params, "volts_per_div")
        dev.set_channel_scale(volts_per_div)
        return _ok("Vertical scale %g V/div" % volts_per_div)
    if action == "get_scale":
        return _ok_read(float(dev.get_channel_scale()), "V/div")

    if action == "set_timebase":
        seconds_per_div = _number(params, "seconds_per_div")
        dev.set_timebase_scale(seconds_per_div)
        return _ok("Timebase %g s/div" % seconds_per_div)
    if action == "get_timebase":
        return _ok_read(float(dev.get_timebase_scale()), "s/div")

    if action == "set_coupling":
        mode = params.get("mode")
        if mode is None:
            raise KeyError("mode")
        dev.set_channel_coupling(mode)
        return _ok("Coupling %s" % mode)
    if action == "get_coupling":
        coupling = dev.get_channel_coupling()
        return _ok("Coupling %s" % coupling, coupling)

    if action == "set_probe":
        ratio = _number(params, "ratio")
        dev.set_channel_probe(ratio)
        return _ok("Probe %gx" % ratio)
    if action == "get_probe":
        return _ok_read(float(dev.get_channel_probe()), "x")

    if action == "set_offset":
        offset = _number(params, "offset")
        dev.set_channel_offset(offset)
        return _ok("Offset %g V" % offset)
    if action == "get_offset":
        return _ok_read(float(dev.get_channel_offset()), "V")

    # Horizontal position: moves the capture window in time relative to the
    # trigger, so signal past the left or right edge can be brought on screen.
    # Not per channel -- one window holds every channel.
    if action == "set_time_offset":
        offset = _number(params, "offset")
        dev.set_timebase_offset(offset)
        return _ok("Time offset %g s" % offset)
    if action == "get_time_offset":
        return _ok_read(float(dev.get_timebase_offset()), "s")

    if action == "trigger_edge":
        return _scope_trigger_edge(dev, params)

    # Reading the trigger back. `trigger_edge` could set all of this and none
    # of it could be read, which left every caller -- the web UI included --
    # showing its own defaults and then sending them back as though they were
    # the instrument's. The capture mode especially: run, single and a
    # completed single-shot each change it without anyone asking.
    if action == "get_capture_mode":
        mode = dev.get_capture_mode()
        return _ok("Trigger mode %s" % mode, mode)
    if action == "get_trigger_source":
        source = dev.get_trigger_source()
        return _ok("Trigger source %s" % source, source)
    if action == "get_trigger_slope":
        slope = dev.get_trigger_slope()
        return _ok("Trigger slope %s" % slope, slope)
    if action == "get_trigger_level":
        return _ok_read(float(dev.get_trigger_level()), "V")

    if action == "capabilities":
        _require_daemon_scope(netname, role, action)
        capabilities = dev.capabilities()
        return _ok("%s, %s channel(s)" % (
            capabilities.get("model") or "scope",
            capabilities.get("analog_channels") or "?"), capabilities)

    if action == "measure_all":
        _require_daemon_scope(netname, role, action)
        return _scope_measure_all(dev)

    # Everything at once, and the trigger on its own. The CLI could set every
    # one of these and read none of them back.
    if action == "get_state":
        _require_daemon_scope(netname, role, action)
        state = dev.get_state()
        return _ok(_describe_state(state), state)
    if action == "get_trigger":
        return _scope_trigger_readback(dev, netname, role)

    # Acquisition, holdoff and roll: what happens between the hardware and a
    # published frame, which the daemon does, in the instrument where it can.
    if action == "set_acquire":
        _require_daemon_scope(netname, role, action)
        if params.get("mode") is None:
            raise KeyError("mode")
        result = dev.set_acquisition(params["mode"], _whole_number(params, "count"))
        return _ok(_describe_acquisition(result), result)
    if action == "get_acquire":
        _require_daemon_scope(netname, role, action)
        result = dev.get_acquisition()
        return _ok(_describe_acquisition(result), result)
    if action == "set_trigger_holdoff":
        _require_daemon_scope(netname, role, action)
        seconds = _number(params, "seconds")
        dev.set_trigger_holdoff(seconds)
        return _ok("Trigger holdoff %s" % _seconds(seconds))
    if action == "get_trigger_holdoff":
        _require_daemon_scope(netname, role, action)
        return _ok_read(float(dev.get_trigger_holdoff()), "s")
    if action == "set_roll":
        _require_daemon_scope(netname, role, action)
        if params.get("mode") is None:
            raise KeyError("mode")
        result = dev.set_roll(params["mode"])
        return _ok(_describe_roll(result), result)
    if action == "get_roll":
        _require_daemon_scope(netname, role, action)
        result = dev.get_roll()
        return _ok(_describe_roll(result), result)

    # How the web UI draws: held by the daemon so the terminal can set it and
    # an open page follows.
    if action == "set_display":
        _require_daemon_scope(netname, role, action)
        settings = {key: params[key] for key in _DISPLAY_SETTINGS if key in params}
        unknown = sorted(set(params) - set(_DISPLAY_SETTINGS))
        if unknown:
            raise ValueError("unknown display setting(s): %s" % ", ".join(unknown))
        display = dev.set_display(**settings)
        return _ok(_describe_display(display), display)
    if action == "get_display":
        _require_daemon_scope(netname, role, action)
        display = dev.get_display()
        return _ok(_describe_display(display), display)

    if action == "fft":
        _require_daemon_scope(netname, role, action)
        result = dev.fft(channel=params.get("channel"),
                         window=params.get("window") or "hann",
                         peaks=_whole_number(params, "peaks", 5))
        return _ok(_describe_spectrum(result), result)

    # Cursors. Placed by typing, in either CLI, and held on the box so both
    # they and the web UI's plot are looking at one set.
    if action in ("set_cursor", "get_cursor", "clear_cursor", "measure_cursor"):
        _require_daemon_scope(netname, role, action)
    if action == "set_cursor":
        return _scope_set_cursor(dev, params)
    if action == "get_cursor":
        return _ok(_describe_cursors(dev.get_cursors()), dev.get_cursors())
    if action == "clear_cursor":
        dev.clear_cursors()
        return _ok("Cursors off")
    if action == "measure_cursor":
        return _scope_measure_cursor(dev)

    if action in _SCOPE_MEASUREMENTS:
        return _scope_measure(dev, netname, action)

    raise UnknownAction(action)


_DISPLAY_SETTINGS = ("persistence", "xy", "zoom", "math", "fft")


def _scope_rec(netname):
    """The scope net's saved record, or None when it cannot be read."""
    try:
        return next((n for n in Net.get_local_nets() if n.get("name") == netname), None)
    except Exception:
        return None


def _require_daemon_scope(netname, role, action):
    """Refuse an action no oscilloscope daemon could carry out for this net.

    Every scope the box supports is driven by a daemon, which does the same
    work whatever the make: a net naming some other instrument is the only
    thing refused here, with the reason rather than a missing attribute.
    """
    from lager.measurement.scope.routing import is_daemon_backed

    rec = _scope_rec(netname)
    if rec is None or is_daemon_backed(rec.get("instrument")):
        return
    raise WrongNetForAction(
        "%s is a %s, which no oscilloscope daemon drives, so it has no %s"
        % (netname, rec.get("instrument") or "scope of unknown make", action))


def _number(params, key):
    """A required parameter as a finite float, refused by name otherwise.

    ``float()`` raises TypeError for a list or an object, which the route
    answers with a 500, and accepts "nan", which no instrument setting takes.
    """
    value = params.get(key)
    if value is None:
        raise KeyError(key)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("%s must be a number, got %r" % (key, value))
    if not math.isfinite(number):
        raise ValueError("%s must be a finite number, got %r" % (key, value))
    return number


def _whole_number(params, key, default=None):
    """An optional parameter as an int, refused by name when it is not one."""
    value = params.get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("%s must be a whole number, got %r" % (key, value))


def _seconds(value):
    """A time for a message, in the unit a scope would print it in."""
    magnitude = abs(value)
    for scale, unit in ((1.0, "s"), (1e-3, "ms"), (1e-6, "us"), (1e-9, "ns")):
        if magnitude >= scale or scale == 1e-9:
            return "%g %s" % (value / scale, unit)
    return "%g s" % value


def _describe_acquisition(result):
    mode = result.get("mode")
    if mode == "average":
        return "Acquisition average of %s captures" % result.get("average_count")
    return "Acquisition %s" % mode


def _describe_roll(result):
    return "Roll %s (%s)" % (result.get("roll"),
                             "rolling now" if result.get("rolling") else "capturing blocks")


def _describe_display(display):
    parts = []
    persistence = display.get("persistence")
    if persistence:
        parts.append("persistence %s" % (
            persistence if persistence == "infinite" else _seconds(float(persistence))))
    if display.get("xy"):
        parts.append("XY")
    zoom = display.get("zoom")
    if zoom:
        parts.append("zoom x%g at %s" % (zoom.get("factor"), _seconds(float(zoom.get("center") or 0))))
    math = display.get("math")
    if math:
        parts.append("math %s" % math.get("expr"))
    fft = display.get("fft")
    if fft:
        parts.append("FFT of %s (%s)" % (fft.get("channel"), fft.get("window")))
    return "Display: " + (", ".join(parts) if parts else "normal")


def _describe_spectrum(result):
    peaks = result.get("peaks") or []
    if not peaks:
        return "No spectral peaks in channel %s" % result.get("channel")
    listed = ", ".join(
        "%s %.1f dBV" % (_hertz(p["frequency_hz"]), p["dbv"]) for p in peaks)
    return "Channel %s spectrum (%s window, %s bins): %s" % (
        result.get("channel"), result.get("window"), _hertz(result.get("resolution_hz") or 0), listed)


def _hertz(value):
    for scale, unit in ((1e9, "GHz"), (1e6, "MHz"), (1e3, "kHz")):
        if abs(value) >= scale:
            return "%.4g %s" % (value / scale, unit)
    return "%.4g Hz" % value


def _describe_state(state):
    trigger = state.get("trigger") or {}
    timebase = state.get("timebase") or {}
    acquisition = state.get("acquisition") or {}
    channels = ", ".join(
        "%s %s %g V/div %s %gx" % (
            c.get("channel"), "on" if c.get("enabled") else "off",
            c.get("volts_per_div") or 0, c.get("coupling"), c.get("attenuation") or 1)
        for c in state.get("channels") or [])
    holdoff = float(trigger.get("holdoff_s") or 0.0)
    return ("%s, %s; %s/div%s; trigger %s %s %s at %g V%s; acquisition %s; channels: %s" % (
        "running" if state.get("acquiring") else "stopped",
        "rolling" if state.get("rolling") else "block mode",
        _seconds(float(timebase.get("time_per_div") or 0)),
        (", offset %s" % _seconds(float(timebase.get("time_offset"))))
        if timebase.get("time_offset") else "",
        state.get("capture_mode"), trigger.get("source"), trigger.get("slope"),
        trigger.get("level") or 0.0,
        (", holdoff %s" % _seconds(holdoff)) if holdoff else "",
        _describe_acquisition(acquisition).replace("Acquisition ", ""),
        channels or "none"))


def _scope_trigger_readback(dev, netname, role):
    """The trigger as the instrument has it, for `lager scope <net> trigger`."""
    trigger = {
        "mode": dev.get_capture_mode(),
        "source": dev.get_trigger_source(),
        "slope": dev.get_trigger_slope(),
        "level": float(dev.get_trigger_level()),
    }
    try:
        _require_daemon_scope(netname, role, "holdoff")
        trigger["holdoff"] = float(dev.get_trigger_holdoff())
    except WrongNetForAction:
        pass
    message = "Trigger %s, source %s, %s, level %g V" % (
        trigger["mode"], trigger["source"], trigger["slope"], trigger["level"])
    if trigger.get("holdoff"):
        message += ", holdoff %s" % _seconds(trigger["holdoff"])
    return _ok(message, trigger)


# CLI action -> (driver measurement name, unit). The names on the left are the
# ones `lager scope measure ...` already sends.
_SCOPE_MEASUREMENTS = {
    "measure_vpp": ("vpp", "V"),
    "measure_vmax": ("vmax", "V"),
    "measure_vmin": ("vmin", "V"),
    "measure_vrms": ("vrms", "V"),
    "measure_vavg": ("vavg", "V"),
    "measure_period": ("period", "s"),
    "measure_freq": ("frequency", "Hz"),
    "measure_dc_pos": ("duty_cycle_pos", "%"),
    "measure_dc_neg": ("duty_cycle_neg", "%"),
    "measure_pulse_width_pos": ("pulse_width_pos", "s"),
    "measure_pulse_width_neg": ("pulse_width_neg", "s"),
    "measure_rise_time": ("rise_time", "s"),
    "measure_fall_time": ("fall_time", "s"),
    # The daemon has computed this from every capture all along; it was the
    # one quantity with no action to ask for it.
    "measure_overshoot": ("overshoot", "%"),
}


# Units for the bulk response, whose keys are the daemon's own field names.
# Not the same spellings the single-measurement actions use: those are the
# short forms the CLI takes, and `duty_cycle_pos` there is
# `duty_cycle_positive` on the wire.
_BULK_MEASURE_UNITS = {
    "vmax": "V", "vmin": "V", "vpp": "V", "vavg": "V", "vrms": "V",
    "overshoot": "%",
    "period": "s", "frequency": "Hz",
    "rise_time": "s", "fall_time": "s",
    "pulse_width_positive": "s", "pulse_width_negative": "s",
    "duty_cycle_positive": "%", "duty_cycle_negative": "%",
}


def _scope_measure_all(dev):
    """Every measurement the capture supports, from one capture.

    The per-quantity actions each take their own capture, so reading a panel
    of them costs a capture apiece and returns values from different moments
    of a live signal -- a set that need not be self-consistent, where vpp does
    not equal vmax - vmin because the two came from different acquisitions.
    One capture answers all of them at once, and consistently.

    Absent quantities are simply not in the dict. A DC level has no period,
    and saying so by omission beats inventing a zero.

    The values go in the message as well as the payload: the web UI's console
    and the CLI both print the message, and a bare count is not an answer to
    somebody who typed `measure all`.
    """
    # The daemon sends an absent quantity as null; it is left out here, as
    # the docstring promises, rather than formatted as a number.
    values = {name: value for name, value in (dev.measure_all() or {}).items()
              if value is not None}
    listed = ", ".join(
        "%s %g %s" % (name, value, _BULK_MEASURE_UNITS.get(name, ""))
        for name, value in values.items())
    return _ok(
        "%d measurement(s)%s" % (len(values), ": " + listed if listed else ""),
        values)


# Cursor readings, in the order a scope stacks them, with the units to print
# them in. Keys are what `cursor_readings` produces.
_CURSOR_READINGS = [
    ("t1", "s"), ("t2", "s"), ("delta_t", "s"), ("frequency", "Hz"),
    ("trace_v1", "V"), ("trace_v2", "V"), ("trace_delta_v", "V"),
    ("v1", "V"), ("v2", "V"), ("delta_v", "V"),
]


def _pair(params, key):
    """Read a cursor pair from either spelling the CLIs use.

    The browser console sends two positional arguments, so `[a, b]`; the host
    CLI has named options, so `{"1": a, "2": b}` is easier to build there.
    Accepting both keeps one action behind both grammars.
    """
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, dict):
        pair = [value.get("1"), value.get("2")]
    elif isinstance(value, (list, tuple)):
        pair = list(value)
    else:
        pair = [value]
    # Named ends make it possible to send one and not the other, which would
    # otherwise reach the driver as a None to multiply by.
    if len(pair) != 2 or any(end is None for end in pair):
        raise ValueError(
            "%s cursors come in a pair, got %r" % (key, value))
    try:
        pair = [float(end) for end in pair]
    except (TypeError, ValueError, OverflowError):
        raise ValueError("%s cursors are numbers, got %r" % (key, value))
    if not all(math.isfinite(end) for end in pair):
        raise ValueError("%s cursors must be finite, got %r" % (key, value))
    return pair


def _describe_cursors(cursors):
    parts = []
    if cursors.get("time"):
        parts.append("time %g s, %g s" % tuple(cursors["time"]))
    if cursors.get("volts"):
        parts.append("volts %g V, %g V" % tuple(cursors["volts"]))
    return ", ".join(parts) if parts else "No cursors set"


def _scope_set_cursor(dev, params):
    time_pair = _pair(params, "time")
    volts_pair = _pair(params, "volts")
    if time_pair is None and volts_pair is None:
        raise UnknownAction("set_cursor with no cursors to place")

    cursors = dev.set_cursors(time=time_pair, volts=volts_pair,
                              channel=params.get("channel"))
    return _ok(_describe_cursors(cursors), cursors)


def _scope_measure_cursor(dev):
    """Where the cursors are and what they read.

    The readings go in the message as well as the payload, since that is what
    both CLIs print, and a cursor whose position you already typed is not the
    interesting half.
    """
    result = dev.measure_cursors()
    readings = result.get("readings") or {}
    if not readings:
        return _ok("No cursors set", result)

    listed = ", ".join(
        "%s %g %s" % (name, readings[name], unit)
        for name, unit in _CURSOR_READINGS if name in readings)

    # A cursor outside the captured window has no signal under it. Worth
    # saying, because the position read back is exactly the one asked for and
    # nothing else in the answer hints at why the voltage is missing.
    missing = [
        name for name, source in (("t1", "trace_v1"), ("t2", "trace_v2"))
        if name in readings and source not in readings]
    if missing and "window_start" in readings:
        listed += ("; %s outside the captured window (%g s to %g s)"
                   % (" and ".join(missing), readings["window_start"],
                      readings["window_end"]))

    return _ok(listed, result)


def _scope_measure(dev, netname, action):
    name, unit = _SCOPE_MEASUREMENTS[action]
    try:
        return _ok_read(float(dev.get_measure_item(name)), unit)
    except DeviceError as e:
        # The driver raises when the quantity is not present in the capture
        # (no period on a DC level, for instance). That is an answer, not a
        # failure, and the CLI prints it as a hint rather than an error.
        message = str(e)
        if "not present in this capture" not in message:
            raise
        return _ok(message)


# Actions that act on one channel. Everything else a scope accepts -- the
# timebase, the horizontal position, the trigger, run/stop/single/force, the
# cursors, whatever the unit reports about itself -- belongs to the
# instrument. The list is the shorter one because most of a scope is global.
_PER_CHANNEL_SCOPE_ACTIONS = frozenset({
    "enable_net", "disable_net", "get_net_enabled",
    "set_scale", "get_scale",
    "set_coupling", "get_coupling",
    "set_probe", "get_probe",
    "set_offset", "get_offset",
    "measure_all",
    "fft",
})

# Per-channel actions that also take the channel as a parameter. Sent to the
# instrument with one named, they say which channel they mean.
_CHANNEL_PARAM_SCOPE_ACTIONS = frozenset({"fft"})


def _refuse_channel_action_on_the_instrument(netname, role, action, params=None):
    """Stop a per-channel command aimed at the scope rather than a channel.

    Only this direction is refused, and the asymmetry is the point rather
    than an oversight. A channel net names exactly one instrument, so a
    timebase sent to one is unambiguous and is carried out -- which also
    means the scripts written before scope nets existed keep working. A
    coupling sent to the instrument names no channel, and picking one would
    be a guess: the driver's fallback is channel A, so the command would land
    somewhere plausible and wrong.
    """
    if role != "scope":
        return
    if action not in _PER_CHANNEL_SCOPE_ACTIONS \
            and action not in _SCOPE_MEASUREMENTS:
        return
    if action in _CHANNEL_PARAM_SCOPE_ACTIONS \
            and (params or {}).get("channel") is not None:
        return

    channels = _scope_channel_nets(netname)
    if channels:
        suggestion = "use one of its channel nets: %s" % ", ".join(channels)
    else:
        suggestion = ("add a scope-channel net for the channel you mean "
                      "(`lager nets tui`)")
    raise WrongNetForAction(
        "%s is the scope itself, and %s acts on one channel -- %s"
        % (netname, action, suggestion))


def _scope_channel_nets(netname):
    """Names of the channel nets on the same instrument, for the message.

    Matched on instrument and address, which is how a bench with two of the
    same model keeps them apart.
    """
    try:
        from lager.nets.scope_migration import unit_of
        nets = Net.get_local_nets()
        me = next((n for n in nets if n.get("name") == netname), None)
        if me is None:
            return []
        return sorted(n.get("name") for n in nets
                      if n.get("role") == "scope-channel"
                      and unit_of(n) == unit_of(me))
    except Exception:
        return []


_TRIGGER_MODES = ("auto", "normal", "norm", "single")


def _scope_trigger_edge(dev, params):
    """Configure an edge trigger, applying only the parts that were given.

    Every field is optional so `lager scope trigger edge --level 1.2` changes
    the level without resetting the source and slope to defaults, which is
    what a caller passing one flag means.
    """
    # Checked before anything is applied, so a bad value changes nothing.
    level = _number(params, "level") if params.get("level") is not None else None
    mode = params.get("mode")
    if mode is not None and str(mode).strip().lower() not in _TRIGGER_MODES:
        raise ValueError("Unknown trigger mode %r; expected auto, normal or single"
                         % (mode,))

    applied = []
    if params.get("source") is not None:
        dev.set_trigger_source(params["source"])
        applied.append("source %s" % params["source"])
    if params.get("slope") is not None:
        dev.set_trigger_slope(params["slope"])
        applied.append("slope %s" % params["slope"])
    if params.get("coupling") is not None:
        # The trigger path's filter, not the channel's input coupling. These
        # are different settings that share a word: this one is DC / AC /
        # LF-reject / HF-reject on the comparator feeding the trigger, and it
        # leaves the displayed trace alone. This called set_channel_coupling,
        # so `trigger coupling ac` switched the input to AC instead -- which
        # moves the waveform on screen and reads as a hardware fault.
        dev.set_trigger_coupling(params["coupling"])
        applied.append("coupling %s" % params["coupling"])
    if level is not None:
        dev.set_trigger_level(level)
        # Said as the scope took it: a Rigol clamps the level to its screen,
        # so 50 V on a 1 V/div screen is 5 V, and the reply used to say 50 V.
        accepted = float(dev.get_trigger_level())
        if "%g" % accepted == "%g" % level:
            applied.append("level %g V" % accepted)
        else:
            applied.append("level %g V (asked for %g V)" % (accepted, level))
    if mode is not None:
        if str(mode).strip().lower() == "single":
            # Selecting single-shot arms it, as it does on a bench scope.
            # Setting the mode alone left the scope sitting in it unarmed, so
            # nothing happened until a capture was started -- and starting one
            # promotes single-shot to auto, since it cannot run continuously.
            # Choosing single was therefore either inert or self-cancelling.
            dev.single()
        else:
            dev.set_capture_mode(mode)
        applied.append("mode %s" % mode)

    if not applied:
        raise UnknownAction("trigger_edge with no settings to apply")
    return _ok("Edge trigger: " + ", ".join(applied))


ROLE_ACTIONS = {
    "gpio": _gpio,
    "adc": _adc,
    "dac": _dac,
    "thermocouple": _thermocouple,
    "dmm": _dmm,
    "ble-sniffer": _ble_sniffer,
    "watt-meter": _watt_meter,
    "eload": _eload,
    "solar": _solar,
    "spi": _spi,
    "i2c": _i2c,
    "energy-analyzer": _energy_analyzer,
    "arm": _arm,
    "scope": _scope,
    "scope-channel": _scope,
    "webcam": _webcam,
    "audio": _audio,
    "router": _router,
    "mikrotik": _router,  # saved-net role alias (NetType.from_role)
    "hsm": _hsm,
}


# Roles that answer to each other's name. A scope and its channels were one
# role until the instrument got a net of its own, and every `lager scope`
# command still sends "scope" whichever it is addressing -- so asking for one
# has to find the other. The saved role is still what comes back, which is
# what the per-channel gate reads.
_ROLE_ALIASES = {
    "scope": ("scope", "scope-channel"),
    "scope-channel": ("scope", "scope-channel"),
}


def _resolve_role(netname, requested_role):
    """Resolve a net's configured role from saved_nets.json (authoritative).

    If requested_role is given it must match a saved (name, role) pair, or one
    the pair answers to; without it, the first saved entry for `netname` wins.
    """
    saved = Net.get_local_nets()
    accepted = _ROLE_ALIASES.get(requested_role, (requested_role,))
    for entry in saved:
        if entry.get("name") != netname:
            continue
        role = entry.get("role")
        if requested_role is None or role in accepted:
            return role
    raise NetNotFound(netname if requested_role is None else "%s (role %s)" % (netname, requested_role))


def _custom_driver_handler(role):
    """The custom-driver handler when ``role`` is an installed driver, else None.

    Built-in roles always win: a driver type may not take a built-in role's
    name (lager.drivers.manifest.RESERVED_TYPES), and ROLE_ACTIONS is checked
    first.
    """
    from lager.drivers import registry
    if not registry.has(role):
        return None
    from lager.http_handlers.drivers_handler import custom_net_action
    return custom_net_action


def register_net_command_routes(app: Flask) -> None:
    """Register the generic /net/command route on the Flask app."""

    @app.route('/net/command', methods=['POST'])
    def net_command_http():
        try:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({'success': False, 'error': 'body must be a JSON object'}), 400
            netname = data.get('netname')
            action = data.get('action')
            params = data.get('params') or {}
            requested_role = data.get('role')

            if not netname or not action:
                return jsonify({'success': False, 'error': 'netname and action are required'}), 400
            if not isinstance(netname, str) or not isinstance(action, str) \
                    or not isinstance(requested_role, (str, type(None))):
                return jsonify({'success': False, 'error': 'netname, action and role must be strings'}), 400
            if not isinstance(params, dict):
                return jsonify({'success': False, 'error': 'params must be a JSON object'}), 400

            try:
                role = _resolve_role(netname, requested_role)
            except NetNotFound as e:
                return jsonify({'success': False, 'error': "Net '%s' not found" % e}), 404

            handler = ROLE_ACTIONS.get(role) or _custom_driver_handler(role)
            if handler is None:
                return jsonify({
                    'success': False,
                    'error': "Role '%s' is not supported by /net/command" % role,
                }), 501

            # Bench policy. The action is judged by the role the policy signed
            # for this net when there is one: the saved role is editable from
            # inside the container, the signed one is not.
            from lager import safety
            from . import policy_gate
            policy_role = safety.role_for_policy(netname) or role
            refused = policy_gate.refusal(
                netname, policy_gate.net_command_action(policy_role, action, params))
            if refused is not None:
                return refused

            try:
                result = handler(netname, role, action, params)
            except (DriverBusy, DriverTimeout, DriverUnavailable, DriverFailed) as e:
                # A custom driver's own sentence; each class carries its status.
                logger.warning("[HTTP] /net/command %s on %s: %s", action, netname, e.message)
                return jsonify({'success': False, 'error': e.message}), e.status
            except WrongNetForAction as e:
                # Already a sentence, and naming the nets that would work.
                return jsonify({'success': False, 'error': str(e)}), 400
            except UnknownAction as e:
                return jsonify({'success': False, 'error': "Unknown action '%s' for %s" % (e, role)}), 400
            except KeyError as e:
                # Missing required param (e.g. dac set without value) or net key.
                return jsonify({'success': False, 'error': 'Missing required value: %s' % e}), 400
            except ValueError as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            except PolicyDenied as e:
                # hardware_service's bench-policy refusal (a name/address
                # mismatch, say): the CLI exits 11 on it.
                return jsonify({'success': False, **e.as_dict()}), 403
            except DeviceError as e:
                if _is_not_ready(e):
                    # The instrument's own sentence, e.g. a PicoScope that is
                    # still opening. Not a hardware error (#682). The status
                    # stays 502, so a client that keys on it is unaffected.
                    logger.warning("[HTTP] /net/command %s on %s: %s", action, netname, e)
                    return jsonify({'success': False, 'error': str(e),
                                    'fault': fault_body(netname, role, False)}), 502
                logger.exception("[HTTP] /net/command hardware error on %s", netname)
                return jsonify({'success': False, 'error': 'Hardware error: %s' % e,
                                'fault': fault_body(netname, role, e.bench_fault,
                                                    reason=refusal_reason(e))}), 502
            except (ConnectionFailed, LagerBackendError) as e:
                if not e.bench_fault:
                    # The script's mistake (an unknown net), not the bench's.
                    # It reached the generic handler below before it was a
                    # LagerBackendError, so it keeps that reply.
                    logger.warning("[HTTP] /net/command %s on %s: %s", action, netname, e)
                    return jsonify({'success': False, 'error': str(e)}), 500
                logger.exception("[HTTP] /net/command hardware error on %s", netname)
                return jsonify({'success': False, 'error': 'Hardware error: %s' % e,
                                'fault': fault_body(netname, role, True)}), 502

            logger.info("[HTTP] /net/command %s on %s (%s)", action, netname, role)
            return jsonify({'success': True, 'action': action, **_json_safe(result)})

        except Exception as e:
            logger.exception("[HTTP] /net/command unexpected error")
            return jsonify({'success': False, 'error': str(e)}), 500
