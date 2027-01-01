# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Bench files: the net list of a bench, as `lager nets apply/diff/export` use it.

A bench file is YAML (JSON is YAML too)::

    summary: Motor controller bench
    nets:
      - name: vdd
        type: power-supply
        instrument: Rigol_DP711
        channel: 1
        safety_limits: {max_voltage: 3.6, max_current: 0.5}
        safe_state: off

An `add-batch` JSON file (a bare list of records with ``role`` and
``address``) is read too.

Nothing here talks to a Box. The commands in ``nets.py`` fetch the instrument
scan and the saved nets and hand them in, which keeps this module testable
without one. The per-net checks are the ones `nets add` and `add-batch`
make (``nets._check_net_record``), so the three cannot drift apart.
"""

from __future__ import annotations

import base64
import binascii
import math
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from importlib import import_module

import yaml

from ...errors import LagerError

# By module path: ``from . import nets`` returns the package's ``nets``
# attribute, which is the click group, not the module.
_nets = import_module(".nets", __package__)

# Keys a net entry in a bench file may carry. ``role`` is the older word for
# ``type`` (saved nets and add-batch files use it).
ENTRY_KEYS = ("name", "type", "role", "instrument", "channel", "address", "params",
              "attaches_to", "safety_limits", "safe_state", "power_up", "script",
              "console", "usb", "usb_device")
TOP_KEYS = ("summary", "nets")

# ``params`` keys that pick pins or an FTDI interface: they decide what the
# net is wired to, and go through the same checks as `nets add --sda/...`.
PIN_PARAM_KEYS = tuple(_nets._BATCH_PARAM_KEYS)
# ``params`` keys the protocol `config` commands store (`lager i2c NET config`,
# `lager spi NET config`) and the uart settings the Box reads. Saved as given.
CONFIG_PARAM_KEYS = {
    "i2c": ("frequency_hz", "pull_ups"),
    "spi": ("mode", "bit_order", "frequency_hz", "word_size", "cs_active", "cs_mode"),
    "uart": ("baudrate", "bytesize", "parity", "stopbits", "xonxoff", "rtscts", "dsrdtr"),
}

# Mirrors box/lager/safe_state.py ALLOWED (a test keeps the two in step).
SAFE_STATE_ALLOWED = {
    "power-supply": ("off",),
    "battery": ("off",),
    "solar": ("off",),
    "eload": ("off",),
    "dac": ("zero",),
    "gpio": ("low", "high"),
}
# Mirrors the closed key set of box/lager/http_handlers/nets_handler.py
# _validate_safety_limits (a test keeps the two in step).
SAFETY_LIMIT_KEYS = ("max_voltage", "max_current", "allow_destructive")

# Saved-net keys a bench file decides. Comparing only these is what makes
# export-then-apply a no-op: anything else on a record (descriptions the
# control plane stores, the Box's own mappings) is left alone.
MANAGED_KEYS = ("role", "instrument", "address", "pin", "channel", "device_path",
                "params", "attaches_to", "safety_limits", "safe_state", "power_up",
                "jlink_script", "openocd_config", "console_net", "usb_net")
# Keys that describe one Box's hardware (a USB port, a capture card, a uart's
# USB identity). Kept on a re-written record only while its address is unchanged.
PER_BOX_KEYS = ("usb_identity", "capture", "unique_id", "serial", "port", "location")

# A uart net on a USB device that is not a bench instrument: the DUT's own
# USB serial port. The file names it by vendor and product ID ('usb_device'),
# and the Box saves it under this instrument name with a model identity
# (box/lager/devices/serial_id.py model_identity), which finds whichever unit
# of that product is plugged in.
USB_DEVICE_INSTRUMENT = "USB_Serial_Device"
_MATCH_MODEL = "model"  # serial_id.MATCH_MODEL (a test keeps the two in step)
_VID_PID_RE = re.compile(r"^([0-9a-fA-F]{4}):([0-9a-fA-F]{4})$")


def usb_device_of(record: dict, scan: list[dict]) -> Optional[tuple]:
    """``(vid:pid, interface)`` for a saved uart net on a USB device that is
    not a bench instrument, else None.

    Two kinds of record count. One saved from a bench file holds a model
    identity. One saved by hand, with a device path on no scanned instrument
    and no USB identity, is known only by the device on that path now, which
    the Box reports as ``live_identity``; while the device is unplugged the
    result is ``(None, None)``.
    """
    if _nets._canonical_role(str(record.get("role") or "")) != "uart":
        return None
    ident = record.get("usb_identity")
    if isinstance(ident, dict) and ident.get("match") == _MATCH_MODEL:
        return f"{ident.get('vid')}:{ident.get('pid')}", ident.get("interface")
    path = str(record.get("device_path") or record.get("pin") or "")
    if ident or not path.startswith("/dev/") or record.get("_pending"):
        return None
    if any(d.get("address") == record.get("address") for d in scan):
        return None
    live = record.get("live_identity")
    if isinstance(live, dict) and live.get("vid") and live.get("pid"):
        return f"{live['vid']}:{live['pid']}", live.get("interface")
    return None, None


_SCRIPT_FIELDS = ("jlink_script", "openocd_config")


def unmanaged_reason(record: dict) -> Optional[str]:
    """Why a saved net is outside what bench files describe, or None.

    Router nets hold a login (with a password) for one Box's network, and
    custom-driver nets depend on a driver installed on that Box. Both keep
    being set up with their own commands; apply, diff and export leave them be.
    """
    instrument = str(record.get("instrument") or "")
    if record.get("role") == "router":
        return "router nets are set up with `lager router add-net`"
    if record.get("role") == "id":
        return "the ID net belongs to this Box; it is set up with `lager id add`"
    if instrument.startswith("custom:"):
        return "custom-driver nets are set up with `lager nets add-custom`"
    return None


# --------------------------------------------------------------------------- #
# Reading a file                                                              #
# --------------------------------------------------------------------------- #

@dataclass
class BenchFile:
    path: str
    summary: Optional[str]
    entries: list[dict]
    legacy: bool = False  # an add-batch JSON list
    #: The folder its scripts are read from. None: the file's own folder on
    #: disk. A file read from git at a revision sets the repo-relative folder.
    folder: Optional[str] = None

    @property
    def base_dir(self) -> str:
        if self.folder is not None:
            return self.folder
        return os.path.dirname(os.path.abspath(self.path))


def load(path: str) -> BenchFile:
    """Parse *path*. Raises LagerError with every structural problem found."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        raise LagerError(f"Bench file not found: {path}")
    except (OSError, UnicodeDecodeError) as exc:
        raise LagerError(f"Cannot read bench file {path}: {exc}")
    return load_text(text, path)


def load_text(text: str, path: str, folder: Optional[str] = None) -> BenchFile:
    """Parse a bench file's *text*; *path* names it in messages.

    *folder* is where its scripts are, for a file not read from disk (one
    read from git at a revision). Raises LagerError like :func:`load`.
    """
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise LagerError(f"{path} is not valid YAML or JSON: {exc}")

    problems: list[str] = []
    legacy = isinstance(doc, list)
    if legacy:
        summary, raw = None, doc
    elif isinstance(doc, dict):
        unknown = sorted(set(doc) - set(TOP_KEYS))
        if unknown:
            problems.append(f"unknown top-level key(s) {', '.join(map(str, unknown))}. "
                            f"Accepted: {', '.join(TOP_KEYS)}.")
        summary = doc.get("summary")
        if summary is not None and not isinstance(summary, str):
            problems.append("'summary' must be text.")
        raw = doc.get("nets")
        if raw is None:
            problems.append("the file has no 'nets' list.")
            raw = []
        elif not isinstance(raw, list):
            problems.append("'nets' must be a list.")
            raw = []
    else:
        raise LagerError(f"{path} must hold a mapping with a 'nets' list.")

    entries: list[dict] = []
    seen: dict[str, int] = {}
    for i, item in enumerate(raw):
        where = f"Net {i + 1}"
        if not isinstance(item, dict):
            problems.append(f"{where}: must be a mapping.")
            continue
        entry = dict(item)
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            problems.append(f"{where}: 'name' is required.")
            continue
        where = f"Net {i + 1} ('{name}')"
        unknown = sorted(set(entry) - set(ENTRY_KEYS), key=str)
        if unknown:
            problems.append(f"{where}: unknown key(s) {', '.join(map(str, unknown))}. "
                            f"Accepted: {', '.join(k for k in ENTRY_KEYS if k != 'role')}.")
        if "type" in entry and "role" in entry and entry["type"] != entry["role"]:
            problems.append(f"{where}: 'type' and 'role' disagree; give one.")
        kind = entry.get("type", entry.get("role"))
        if not isinstance(kind, str) or not kind.strip():
            problems.append(f"{where}: 'type' is required.")
            continue
        entry["type"] = _nets._canonical_role(kind.strip())
        entry.pop("role", None)
        if entry.get("usb_device") is not None:
            if entry["type"] != "uart":
                problems.append(f"{where}: only uart nets take 'usb_device'.")
            for key in ("instrument", "address", "usb"):
                if entry.get(key):
                    problems.append(f"{where}: give 'usb_device' or '{key}', not both. "
                                    f"'usb_device' is for a serial port on the DUT's "
                                    f"own USB connection, which is on no instrument.")
        elif not entry.get("instrument") and not entry.get("address"):
            problems.append(f"{where}: 'instrument' is required"
                            + (", or 'usb_device' for the DUT's own USB serial port."
                               if entry["type"] == "uart" else "."))
        if name in seen:
            problems.append(f"{where}: the name is already used by net {seen[name]}. "
                            f"Net names must be unique in the file.")
        else:
            seen[name] = i + 1
        entry["_label"] = where
        entries.append(entry)

    if problems:
        raise LagerError(f"{path} has problems:\n  " + "\n  ".join(problems))
    return BenchFile(path=path, summary=summary, entries=entries, legacy=legacy,
                     folder=folder)


# --------------------------------------------------------------------------- #
# Turning entries into the records the Box saves                              #
# --------------------------------------------------------------------------- #

def _check_safety_limits(value) -> tuple[Optional[dict], Optional[str]]:
    if not isinstance(value, dict):
        return None, "safety_limits must be a mapping."
    out: dict = {}
    for key, v in value.items():
        if key not in SAFETY_LIMIT_KEYS:
            return None, (f"safety_limits: unknown key '{key}'. Accepted: "
                          f"{', '.join(SAFETY_LIMIT_KEYS)}.")
        if key == "allow_destructive":
            if not isinstance(v, bool):
                return None, "safety_limits: allow_destructive must be true or false."
            out[key] = v
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None, f"safety_limits: {key} must be a number."
        v = float(v)
        if not math.isfinite(v) or v <= 0:
            return None, f"safety_limits: {key} must be a finite number above zero."
        out[key] = v
    return (out or None), None


def _uart_ports(device: dict) -> list:
    """The adapter's uart ports, as the Box lists them: sorted by USB
    interface, so port 0 is channel A."""
    return list(_nets.uart_channel_paths(
        device, (device.get("channels") or {}).get("uart") or []))


def _as_port(value, ports: list) -> Optional[int]:
    """An interface or channel number as a port number on this adapter."""
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    if len(ports) == 1:
        return 0  # one port: whatever number the chip gives its interface
    return number if 0 <= number < len(ports) else None


def device_for(record: dict, scan: list[dict]) -> Optional[dict]:
    """The scanned instrument a saved net is on, or None.

    Clone adapters that share a USB serial share an address too, so for a
    uart net the one whose ports include the net's path is preferred.
    """
    same = [d for d in scan if d.get("address") == record.get("address")]
    path = record.get("device_path") or record.get("pin")
    for d in same:
        if path and path in _uart_ports(d):
            return d
    return same[0] if same else None


def uart_port(record: dict, device: Optional[dict]) -> Optional[int]:
    """Which port of its adapter a saved uart net uses, or None if unknown.

    The port's tty path belongs to one Box and can change on that Box after a
    reboot or replug, while the net keeps working: the Box finds the port
    again from the net's USB identity. So a uart net is compared, and
    exported, by adapter and port number, never by path. In order:

    1. the USB identity the Box stored with the net. The Box itself opens
       the port this names, whatever the saved path says: after the ports
       are numbered again, the saved path can be a different port of the
       same adapter;
    2. the saved path, when the adapter reports it right now;
    3. ``channel``, only for a net saved by the adapter's USB serial, where
       the Box itself reads ``channel`` as the interface. (`add-all` stores
       ``channel: "0"`` for every port, so it is not trusted otherwise.)
    """
    identity = record.get("usb_identity")
    if device is None:
        # The adapter is not in the scan, e.g. its hub port is off. Its USB
        # identity still says which interface the net uses.
        if isinstance(identity, dict) and identity.get("interface") is not None:
            try:
                return int(str(identity["interface"]))
            except ValueError:
                return None
        return None
    ports = _uart_ports(device)
    if not ports:
        return None
    if isinstance(identity, dict) and identity.get("interface") is not None:
        port = _as_port(identity["interface"], ports)
        if port is not None:
            return port
    path = record.get("device_path") or record.get("pin")
    if path in ports:
        return ports.index(path)
    pin = str(record.get("pin") or "")
    if pin and not pin.startswith("/dev/") and pin == str(device.get("serial") or ""):
        return _as_port(record.get("channel") or 0, ports)
    return None


@dataclass
class Resolved:
    records: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def resolve(bench: BenchFile, scan: list[dict],
            read_file: Callable[[str], bytes] | None = None) -> Resolved:
    """Turn every entry into the record `nets add` would save, on this Box.

    *scan* is the Box's instrument scan. Each net's instrument is found in it
    by name, so one file fits every Box with the same instruments; a net
    names an ``address`` only to pick one of two units of the same model.
    All problems are collected; nothing may be saved while there are any.
    """
    read_file = read_file or _read_bytes
    out = Resolved()
    by_address = {d.get("address"): d for d in scan}
    file_names = {e["name"] for e in bench.entries}
    uart_names = {e["name"] for e in bench.entries if e["type"] == "uart"}
    usb_names = {e["name"] for e in bench.entries if e["type"] == "usb"}
    # uart nets that name their hub port, by adapter model: two or more of
    # one model are told apart by switching their ports (see Pending).
    linked_by_model: dict[str, int] = {}
    for e in bench.entries:
        if e["type"] == "uart" and e.get("usb") and not e.get("address"):
            model = _nets.canonical_instrument(e.get("instrument"))
            linked_by_model[model] = linked_by_model.get(model, 0) + 1

    for entry in bench.entries:
        label = entry["_label"]
        role = entry["type"]
        problems: list[str] = []

        if entry.get("usb_device") is not None:
            record, problems = _usb_device_uart(entry, label, bench, read_file,
                                                file_names, uart_names)
            out.problems.extend(problems)
            out.records.append(record)
            continue

        # The instrument this net is on.
        device = None
        pending = False
        address = entry.get("address")
        wanted = entry.get("instrument")
        usb = entry.get("usb")
        if usb is not None:
            if role != "uart":
                problems.append(f"{label}: only uart nets take 'usb'.")
            elif usb not in usb_names:
                problems.append(f"{label}: usb '{usb}' must name a usb net in this "
                                f"file (the hub port that powers the adapter).")
        if address:
            device = by_address.get(address)
            if device is None:
                problems.append(f"{label}: no instrument at {address} on this Box.")
            elif wanted and (_nets.canonical_instrument(device.get("name"))
                             != _nets.canonical_instrument(wanted)):
                problems.append(f"{label}: the instrument at {address} is "
                                f"{device.get('name')}, not {wanted}.")
        else:
            matches = [d for d in scan if _nets.canonical_instrument(d.get("name"))
                       == _nets.canonical_instrument(wanted)]
            model = _nets.canonical_instrument(wanted)
            if role == "uart" and usb and (len(matches) != 1
                                           or linked_by_model.get(model, 0) > 1):
                # Which adapter is which is found by switching hub ports when
                # the net is applied; an adapter whose port is off is not in
                # the scan, so the scan alone cannot say.
                pending = True
            elif not matches:
                problems.append(f"{label}: no {wanted} is connected to this Box. "
                                f"`lager instruments` lists what is.")
            elif len(matches) > 1:
                # Counted by device, not address: clones that share a serial
                # share an address too.
                listed = ", ".join(sorted(str(d.get("address")) for d in matches))
                hint = (" For uart adapters, add 'usb' naming the hub port that "
                        "powers each one." if role == "uart" else "")
                problems.append(f"{label}: this Box has more than one {wanted} "
                                f"({listed}). Add 'address' to pick one.{hint}")
            else:
                device = matches[0]
        if pending:
            out.problems.extend(problems)
            record, more = _pending_uart(entry, label, wanted, usb)
            out.problems.extend(more)
            out.records.append(record)
            continue
        if device is None:
            out.problems.extend(problems)
            continue
        instrument = device.get("name") or wanted
        address = device.get("address")

        # Params: pins and interface go through the `nets add` checks; the
        # protocol settings are stored as given.
        params = entry.get("params")
        pin_params, config_params = None, {}
        if params is not None:
            if not isinstance(params, dict):
                problems.append(f"{label}: 'params' must be a mapping.")
                params = {}
            allowed_config = CONFIG_PARAM_KEYS.get(role, ())
            unknown = sorted(set(params) - set(PIN_PARAM_KEYS) - set(allowed_config))
            if unknown:
                accepted = sorted(set(PIN_PARAM_KEYS) | set(allowed_config))
                problems.append(f"{label}: unknown params key(s) {', '.join(unknown)}. "
                                f"Accepted for {role}: {', '.join(accepted)}.")
            pin_params = {k: v for k, v in params.items() if k in PIN_PARAM_KEYS} or None
            config_params = {k: v for k, v in params.items() if k in allowed_config}

        # The channel. A uart's channel is a tty path, which differs per Box,
        # so the file gives the port's position on the adapter (0 = first).
        channel = entry.get("channel")
        uart_path = None
        if role == "uart":
            ports = _uart_ports(device)
            if isinstance(channel, str) and channel.startswith("/dev/"):
                uart_path = channel
            else:
                index = 0 if channel is None else channel
                if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                    problems.append(f"{label}: a uart channel is the port number on "
                                    f"the adapter (0 for the first), not '{channel}'.")
                elif index >= len(ports):
                    problems.append(f"{label}: {instrument} has {len(ports)} uart "
                                    f"port(s); there is no port {index}.")
                else:
                    channel = ports[index]
        elif channel is None:
            # Pins given in params replace the channel, as in `nets add`.
            channel = "custom" if pin_params and any(
                k != "interface" for k in pin_params) else ""
        channel = str(channel) if channel is not None else ""

        net_data = {"name": entry["name"], "role": role, "channel": channel,
                    "address": address}
        if pin_params:
            net_data["params"] = pin_params
        if entry.get("power_up") is not None:
            net_data["power_up"] = entry["power_up"]
        record, checks = _nets._check_net_record(
            label, net_data, instrument, by_address.get, lambda: scan, like_add=True)
        problems.extend(checks)
        if uart_path:
            record["device_path"] = uart_path
            record["instrument"] = instrument
        if config_params:
            record["params"] = {**(record.get("params") or {}), **config_params}
        if usb:
            record["usb_net"] = usb

        problems.extend(_finish_record(entry, label, role, record, bench, read_file,
                                       file_names, uart_names))
        out.problems.extend(problems)
        out.records.append(record)
    return out


def _uart_config_params(entry: dict, label: str, record: dict) -> list[str]:
    """Store a uart entry's port settings on *record*; returns the problems."""
    params = entry.get("params")
    if params is None:
        return []
    if not isinstance(params, dict):
        return [f"{label}: 'params' must be a mapping."]
    allowed = CONFIG_PARAM_KEYS["uart"]
    unknown = sorted(set(params) - set(allowed))
    if unknown:
        return [f"{label}: unknown params key(s) {', '.join(unknown)}. "
                f"Accepted for uart: {', '.join(allowed)}."]
    if params:
        record["params"] = dict(params)
    return []


def _usb_device_uart(entry, label, bench, read_file, file_names,
                     uart_names) -> tuple[dict, list]:
    """A uart net on the DUT's own USB serial port, named by vendor and
    product ID. Nothing is looked up in the scan: the DUT need not be plugged
    in, or powered, when the file is applied."""
    problems: list[str] = []
    text = str(entry["usb_device"]).strip()
    match = _VID_PID_RE.match(text)
    if not match:
        problems.append(f"{label}: usb_device is the device's USB vendor and product "
                        f"ID, such as '1915:520f' (in quotes), not '{text}'.")
    vid_pid = f"{match.group(1)}:{match.group(2)}".lower() if match else text
    interface = entry.get("channel")
    if interface is not None and (isinstance(interface, bool)
                                  or not isinstance(interface, int) or interface < 0):
        problems.append(f"{label}: with usb_device, 'channel' is the USB interface "
                        f"number of the port (leave it out for the device's first "
                        f"port), not '{interface}'.")
        interface = None
    vid, _, pid = vid_pid.partition(":")
    record: dict = {
        "name": entry["name"], "role": "uart", "instrument": USB_DEVICE_INSTRUMENT,
        "address": f"usb:{vid_pid}", "pin": f"usb:{vid_pid}",
        "usb_identity": {"vid": vid, "pid": pid, "serial": None, "port_path": None,
                         "interface": interface, "match": _MATCH_MODEL},
    }
    problems.extend(_uart_config_params(entry, label, record))
    if entry.get("power_up") is not None:
        problems.append(f"{label}: power_up is for gpio nets.")
    problems.extend(_finish_record(entry, label, "uart", record, bench, read_file,
                                   file_names, uart_names))
    return record, problems


def _pending_uart(entry: dict, label: str, wanted: str, usb: str) -> tuple[dict, list]:
    """A uart net whose adapter is found by switching its hub port on apply.

    The record has no address or pin yet; ``_pending`` marks it, ``_port`` is
    the port number on the adapter and ``_model`` the adapter model. Keys that
    start with ``_`` are never saved.
    """
    problems: list[str] = []
    channel = entry.get("channel")
    index = 0 if channel is None else channel
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        problems.append(f"{label}: a uart channel is the port number on the adapter "
                        f"(0 for the first), not '{channel}'.")
        index = 0
    params = entry.get("params")
    record: dict = {"name": entry["name"], "role": "uart", "instrument": wanted,
                    "usb_net": usb, "_pending": True, "_port": index,
                    "_model": _nets.canonical_instrument(wanted)}
    if params is not None:
        if not isinstance(params, dict):
            problems.append(f"{label}: 'params' must be a mapping.")
        else:
            allowed = CONFIG_PARAM_KEYS["uart"]
            unknown = sorted(set(params) - set(allowed))
            if unknown:
                problems.append(f"{label}: unknown params key(s) {', '.join(unknown)}. "
                                f"Accepted for uart: {', '.join(allowed)}.")
            elif params:
                record["params"] = dict(params)
    if entry.get("power_up") is not None:
        problems.append(f"{label}: power_up is for gpio nets.")
    problems.extend(_finish_record(entry, label, "uart", record, None, None, set(), set()))
    return record, problems


def finish_pending(record: dict, device: dict) -> dict:
    """The record to save once switching found *device* as this net's adapter."""
    ports = _uart_ports(device)
    path = ports[record["_port"]]
    out = {k: v for k, v in record.items() if not k.startswith("_")}
    out.update({"instrument": device.get("name") or record["instrument"],
                "address": device.get("address"), "pin": path, "device_path": path})
    return out


def _finish_record(entry, label, role, record, bench, read_file, file_names,
                   uart_names) -> list[str]:
    """The keys every net may carry after its wiring: signals, limits, safe
    state, a debug script and console. Returns the problems found."""
    problems: list[str] = []
    if "attaches_to" in entry:
        signals = entry["attaches_to"]
        if isinstance(signals, str):
            signals = [signals]
        if not isinstance(signals, list) or not all(isinstance(s, str) for s in signals):
            problems.append(f"{label}: 'attaches_to' must be a list of signal names.")
        elif signals:
            record["attaches_to"] = list(signals)

    if entry.get("safety_limits") is not None:
        limits, err = _check_safety_limits(entry["safety_limits"])
        if err:
            problems.append(f"{label}: {err}")
        elif limits:
            record["safety_limits"] = limits

    if entry.get("safe_state") is not None:
        # YAML reads a bare `off` as false.
        raw_state = entry["safe_state"]
        state = "off" if raw_state is False else str(raw_state).strip().lower()
        allowed = SAFE_STATE_ALLOWED.get(role, ())
        if state not in allowed:
            problems.append(f"{label}: safe_state '{state}' is not "
                            f"allowed for {role}"
                            + (f"; use {' or '.join(allowed)}." if allowed
                               else "; this type cannot have one."))
        else:
            record["safe_state"] = state

    if entry.get("script") is not None:
        if role != "debug":
            problems.append(f"{label}: only debug nets take a script.")
        else:
            field_name, encoded, err = _load_script(
                bench.base_dir, entry["script"], read_file)
            if err:
                problems.append(f"{label}: {err}")
            else:
                record[field_name] = encoded

    if entry.get("console") is not None:
        console = entry["console"]
        if role != "debug":
            problems.append(f"{label}: only debug nets take a console.")
        elif console not in uart_names:
            hint = (" It is in the file but is not a uart net."
                    if console in file_names else "")
            problems.append(f"{label}: console '{console}' must name a uart net "
                            f"in this file.{hint}")
        else:
            record["console_net"] = console

    return problems


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _load_script(base_dir: str, rel: str, read_file) -> tuple[str, str, Optional[str]]:
    """Read a debug script named in the file. Returns (field, base64, error)."""
    if not isinstance(rel, str) or not rel:
        return "", "", "'script' must be a path."
    if os.path.isabs(rel):
        return "", "", f"script '{rel}' must be a path inside the bench folder."
    path = os.path.normpath(os.path.join(base_dir, rel))
    if os.path.commonpath([path, base_dir]) != base_dir:
        return "", "", f"script '{rel}' must be a path inside the bench folder."
    try:
        raw = read_file(path)
    except OSError as exc:
        return "", "", f"cannot read script '{rel}': {exc.strerror or exc}"
    backend = _nets._sniff_script_backend(os.path.basename(path), raw)
    if backend is None:
        return "", "", (f"cannot tell whether script '{rel}' is a J-Link script or "
                        f"an OpenOCD config. Name it *.JLinkScript, *.cfg or *.tcl.")
    field_name = "jlink_script" if backend == "jlink" else "openocd_config"
    return field_name, base64.b64encode(raw).decode("ascii"), None


# --------------------------------------------------------------------------- #
# Comparing with a Box                                                        #
# --------------------------------------------------------------------------- #

@dataclass
class Diff:
    missing: list[dict] = field(default_factory=list)   # in the file, not on the Box
    extra: list[dict] = field(default_factory=list)     # on the Box, not in the file
    changed: list[tuple[dict, dict, dict]] = field(default_factory=list)
    same: list[dict] = field(default_factory=list)
    ignored: list[tuple[dict, str]] = field(default_factory=list)

    @property
    def matches(self) -> bool:
        return not (self.missing or self.extra or self.changed)


def _managed(record: dict, scan: list[dict]) -> dict:
    out = {}
    uart = _nets._canonical_role(str(record.get("role") or "")) == "uart"
    usb_device = usb_device_of(record, scan)
    if usb_device:
        # On the DUT's own USB port: compared by the device's IDs, whether the
        # net was saved from a bench file or by hand with a by-id path. A
        # by-path net whose device is unplugged cannot be compared.
        out["usb device"] = usb_device[0] or "unknown (not connected)"
        out["usb interface"] = usb_device[1]
        for key in MANAGED_KEYS:
            if key in ("instrument", "address", "pin", "channel", "device_path"):
                continue
            value = record.get(key)
            if value in (None, "", [], {}):
                continue
            out[key] = _nets._canonical_role(str(value)) if key == "role" else value
        return out
    if uart:
        # Compared by port number on the adapter (see uart_port), not by the
        # tty path, which differs between Boxes and can change on one.
        if record.get("_pending"):
            port = record["_port"]
        else:
            port = uart_port(record, device_for(record, scan))
        out["uart port"] = "unknown" if port is None else port
    for key in MANAGED_KEYS:
        if uart and key in ("pin", "channel", "device_path"):
            continue
        value = record.get(key)
        if value in (None, "", [], {}):
            continue
        if key == "instrument":
            value = _nets.canonical_instrument(value)
        elif key == "role":
            value = _nets._canonical_role(str(value))
        elif key in ("pin", "channel"):
            value = str(value)
        out[key] = value
    return out


def compare(wanted: list[dict], saved: list[dict], scan: list[dict]) -> Diff:
    """Compare resolved file records with the Box's saved nets, by name and type.

    ``changed`` holds ``(file record, Box record, {field: (Box value, file
    value)})``.
    """
    diff = Diff()
    box: dict[tuple, dict] = {}
    for rec in saved:
        reason = unmanaged_reason(rec)
        if reason:
            diff.ignored.append((rec, reason))
            continue
        box[(rec.get("name"), _nets._canonical_role(str(rec.get("role") or "")))] = rec
    for rec in wanted:
        key = (rec["name"], _nets._canonical_role(rec["role"]))
        have = box.pop(key, None)
        if have is None:
            diff.missing.append(rec)
            continue
        a, b = _managed(rec, scan), _managed(have, scan)
        if "usb interface" in a and a["usb interface"] is None:
            # The file names no interface: the device's first port. A net
            # saved by hand records whichever interface it was on.
            a.pop("usb interface")
            b.pop("usb interface", None)
        if rec.get("_pending"):
            # Which adapter it is was settled by switching its hub port when
            # the net was saved; the Box finds it again from its USB identity.
            # The file cannot name the adapter, so only its model is compared.
            a.pop("address", None)
            b.pop("address", None)
        fields = {k: (b.get(k), a.get(k))
                  for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}
        if fields:
            diff.changed.append((rec, have, fields))
        else:
            diff.same.append(rec)
    diff.extra.extend(box.values())
    return diff


def describe_value(key: str, value) -> str:
    if value in (None, "", [], {}):
        return "(none)"
    if key in _SCRIPT_FIELDS:
        try:
            size = len(base64.b64decode(value))
        except (binascii.Error, ValueError, TypeError):
            size = len(str(value))
        return f"<{size} bytes>"
    return str(value)


def merge_for_replace(wanted: dict, have: dict) -> dict:
    """The record that replaces *have*: the file's fields, plus what the file
    does not manage (descriptions the control plane stores, aliases), plus the
    Box-specific hardware keys while the net stays on the same instrument."""
    out = dict(wanted)
    same_hw = (have.get("address") == wanted.get("address")
               and str(have.get("pin")) == str(wanted.get("pin")))
    if _nets._canonical_role(str(wanted.get("role") or "")) == "uart":
        # The file's path is the port's path now; the Box takes the new USB
        # identity from it when the net is saved.
        same_hw = False
    for key, value in have.items():
        if key in MANAGED_KEYS or key in out or key in ("mappings", "scope_points",
                                                         "live_path", "live_identity"):
            continue
        if key in PER_BOX_KEYS and not same_hw:
            continue
        out[key] = value
    return out


# --------------------------------------------------------------------------- #
# Writing a file from a Box                                                   #
# --------------------------------------------------------------------------- #

@dataclass
class Exported:
    doc: dict
    scripts: dict[str, bytes]          # path relative to the bench file -> bytes
    skipped: list[tuple[str, str]]     # (net name, reason)
    warnings: list[str] = field(default_factory=list)


def export(saved: list[dict], scan: list[dict], summary: Optional[str] = None) -> Exported:
    """Write the Box's nets as a bench file that applies back with no change."""
    # Counted by device, not address: clones that share a serial share an
    # address too.
    same_model: dict[str, int] = {}
    for d in scan:
        model = _nets.canonical_instrument(d.get("name"))
        same_model[model] = same_model.get(model, 0) + 1
    warnings: list[str] = []

    nets_out: list[dict] = []
    scripts: dict[str, bytes] = {}
    skipped: list[tuple[str, str]] = []
    for rec in sorted(saved, key=lambda r: _nets._natural_sort_key(str(r.get("name")))):
        name = str(rec.get("name"))
        reason = unmanaged_reason(rec)
        if reason:
            skipped.append((name, reason))
            continue
        role = rec.get("role")
        instrument = rec.get("instrument")
        usb_device = usb_device_of(rec, scan)
        if usb_device:
            if usb_device[0] is None:
                skipped.append((name, "it is a serial port on a USB device that is not "
                                      "connected now, so its vendor and product ID "
                                      "cannot be read. Connect the device and export "
                                      "again, or add the net to the file yourself with "
                                      "'usb_device: VID:PID'"))
                continue
            entry = {"name": name, "type": "uart", "usb_device": usb_device[0]}
            if usb_device[1] not in (None, 0):
                entry["channel"] = usb_device[1]
            if rec.get("params"):
                entry["params"] = dict(rec["params"])
            for key in ("attaches_to", "safety_limits", "safe_state"):
                if rec.get(key) not in (None, "", [], {}):
                    entry[key] = rec[key]
            nets_out.append(entry)
            continue
        entry: dict = {"name": name, "type": role, "instrument": instrument}
        address = rec.get("address")
        device = device_for(rec, scan)
        hub_linked = role == "uart" and bool(rec.get("usb_net"))
        if device is None and not hub_linked:
            skipped.append((name, f"its instrument ({instrument} at {address}) is "
                                  f"not connected, so where it plugs in cannot be checked"))
            continue
        if not hub_linked and same_model.get(_nets.canonical_instrument(instrument), 0) > 1:
            entry["address"] = address
            if role == "uart":
                warnings.append(
                    f"'{name}': this Box has more than one {instrument}, so the file "
                    f"names its address, which only fits this Box. Add 'usb' naming "
                    f"the hub port that powers it, and remove 'address'.")
        if hub_linked:
            entry["usb"] = rec["usb_net"]

        params = dict(rec.get("params") or {})
        pins = {k: params.pop(k) for k in list(params)
                if k in _nets._BATCH_PIN_PARAMS}
        if role == "uart":
            port = uart_port(rec, device)
            if port is None:
                skipped.append((name, "which port of its adapter it uses cannot be "
                                      "told from its saved record"))
                continue
            if port != 0:
                entry["channel"] = port
        elif pins:
            pass  # the pins below replace the channel
        elif rec.get("pin") not in (None, ""):
            entry["channel"] = _plain(rec.get("pin"))
        out_params: dict = {}
        for key, dio in pins.items():
            out_params[key] = _nets._labjack_pin_name(int(dio)) if isinstance(dio, int) else dio
        out_params.update(params)
        if out_params:
            entry["params"] = out_params
        for key in ("attaches_to", "safety_limits", "safe_state", "power_up"):
            if rec.get(key) not in (None, "", [], {}):
                entry[key] = rec[key]
        for field_name, suffix in (("jlink_script", ".JLinkScript"),
                                   ("openocd_config", ".cfg")):
            if rec.get(field_name):
                rel = f"scripts/{_safe_filename(name)}{suffix}"
                scripts[rel] = base64.b64decode(rec[field_name])
                entry["script"] = rel
        if rec.get("console_net"):
            entry["console"] = rec["console_net"]
        nets_out.append(entry)

    doc: dict = {}
    if summary:
        doc["summary"] = summary
    doc["nets"] = nets_out
    return Exported(doc=doc, scripts=scripts, skipped=skipped, warnings=warnings)


def _plain(value):
    """A channel as YAML should show it: 1, not '1'."""
    text = str(value)
    return int(text) if text.isdigit() and str(int(text)) == text else text


def _safe_filename(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name) or "net"


def dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=None,
                          allow_unicode=True, width=100)
