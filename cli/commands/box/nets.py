# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
nets.py – "lager nets …" CLI group
-------------------------------------------
List all saved nets
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, List, Optional
from collections import defaultdict

import click
from ...output import json_flag_default
from texttable import Texttable
import shutil
from urllib.parse import quote as _quote

from ...context import get_default_box
from ...core.net_group import NetGroupHelpMixin
from ...core.net_helpers import NET_HTTP_PORT, echo_box_request_failure
from ...core.param_types import parse_finite
from ...errors import LagerError
from ...sort_utils import natural_sort_key as _natural_sort_key
from ._device_identity import ambiguous_addresses, describe_ambiguity
from .net_tui import dual_role_notice, launch_tui, uart_channel_paths


# --------------------------------------------------------------------------- #
# Box HTTP helpers (:9000)                                                    #
#                                                                             #
# All net management goes over the box's long-lived HTTP server: /nets/list,  #
# PUT /nets/<name>, DELETE /nets[/name], /instruments/list, and the           #
# /custom-devices/* assignment routes. The old path uploaded net.py /         #
# query_instruments.py / custom_devices.py to the :5000 exec service per      #
# call; there is intentionally no :5000 fallback.                             #
# --------------------------------------------------------------------------- #

_NETS_HTTP_TIMEOUT = 30  # instrument scans probe hardware; give them headroom


def _box_request(ctx: click.Context, box_ip: str, method: str, path: str,
                 json_body=None, params=None) -> Any:
    """One HTTP round-trip to the box's :9000 API; exits on failure.

    Returns the parsed JSON body. Non-2xx responses print the box's `error`
    field and exit(1). 404s from missing routes get an "update the box" hint
    since they usually mean the box image predates the endpoint.
    """
    import requests
    from ...gateway_auth import auth_headers_for_box
    from ...box_storage import _check_gateway

    url = f"http://{box_ip}:{NET_HTTP_PORT}{path}"
    try:
        resp = requests.request(method, url, json=json_body, params=params,
                                headers=auth_headers_for_box(box_ip),
                                timeout=_NETS_HTTP_TIMEOUT)
        resp = _check_gateway(resp, box_ip)
    except (requests.ConnectionError, requests.Timeout) as e:
        echo_box_request_failure(box_ip, e, timeout=_NETS_HTTP_TIMEOUT)
        ctx.exit(1)
    except requests.RequestException as e:
        click.secho(f"Error: request to box failed: {e}", fg="red", err=True)
        ctx.exit(1)

    try:
        body = resp.json()
    except ValueError:
        click.secho(
            f"Error: box returned a non-JSON response (HTTP {resp.status_code}).",
            fg="red", err=True,
        )
        ctx.exit(1)

    if 200 <= resp.status_code < 300:
        return body

    error = (body.get("error") if isinstance(body, dict) else None) \
        or f"HTTP {resp.status_code}"
    click.secho(f"Error: {error}", fg="red", err=True)
    if resp.status_code == 404 and "not found" not in str(error).lower():
        click.echo(
            f"This box image can predate '{path}'; update the box "
            f"(lager update).", err=True)
    ctx.exit(1)


def _fetch_net_state(box_ip: str):
    """GET /nets/state — live state for every saved net.

    Returns the parsed list on success, or ``None`` when the box does not
    serve the endpoint (HTTP 404/405 — older box image). Returns ``[]`` on
    transient errors so the caller can still render the table with ``–``
    placeholders.
    """
    import requests
    from ...gateway_auth import auth_headers_for_box

    url = f"http://{box_ip}:{NET_HTTP_PORT}/nets/state"
    try:
        resp = requests.get(url, headers=auth_headers_for_box(box_ip),
                            timeout=_NETS_HTTP_TIMEOUT)
    except (requests.ConnectionError, requests.Timeout):
        return []
    except requests.RequestException:
        return []

    if resp.status_code in (404, 405):
        return None  # endpoint missing → signal caller to show upgrade hint

    try:
        data = resp.json()
    except ValueError:
        return []

    return data if isinstance(data, list) else []


def _fetch_saved_nets(ctx: click.Context, box_ip: str) -> List[dict]:
    """GET /nets/list — the full saved-net records."""
    records = _box_request(ctx, box_ip, "GET", "/nets/list")
    # Tolerate the older {"nets": [...]} wrapper shape.
    if isinstance(records, dict):
        records = records.get("nets", [])
    return records if isinstance(records, list) else []


def _save_net_http(ctx: click.Context, box_ip: str, record: dict,
                   old_name: str | None = None) -> None:
    """PUT /nets/<name> — create or replace a net (rename when old_name given).

    Strips `live_path`: it's a list-time annotation on uart nets, not part
    of the stored record, and round-tripping it would persist a stale path.
    """
    record = {k: v for k, v in record.items() if k != "live_path"}
    _box_request(ctx, box_ip, "PUT",
                 f"/nets/{_quote(str(old_name or record.get('name')), safe='')}",
                 json_body=record)
    _forget_cached_debug_nets(box_ip)


def _forget_cached_debug_nets(box_ip: str) -> None:
    """Drop `lager debug`'s cached nets for the box; see forget_box_debug_nets."""
    from ..development.debug.net_cache import forget_box_debug_nets
    forget_box_debug_nets(box_ip)


def _fetch_instruments(ctx: click.Context, box_ip: str) -> List[dict]:
    """GET /instruments/list — detected instruments (incl. custom devices)."""
    result = _box_request(ctx, box_ip, "GET", "/instruments/list")
    return result if isinstance(result, list) else []

def _debug_channel_suffix(value) -> str:
    """Return the ``@<channel>`` portion of a debug net's device field.

    Multi-channel FTDIs encode the interface index in the device field as
    ``STM32F4x@A``; this helper extracts the trailing ``@A``/``@0``/``@B``
    (lower-cased, leading ``@`` retained) so two saved nets on the same
    physical probe can be compared by channel. Returns ``""`` when no
    suffix is present — that's the implicit channel A.
    """
    if not value:
        return ""
    s = str(value)
    if "@" not in s:
        return ""
    return f"@{s.rpartition('@')[2].lower()}"


_VISA_SERIAL_RE = re.compile(
    r'USB\d*::0x[0-9A-Fa-f]+::0x[0-9A-Fa-f]+::([^:]+)::INSTR',
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# Debug-script backend detection (mirror of box/lager/debug/probes.py).       #
#                                                                             #
# Kept duplicated client-side on purpose: detection has to work against any   #
# box version, including ones older than the smart `set-script` change. The   #
# only state we need is the net record (from `GET /nets/list`) plus the file  #
# the user just handed us.                                                    #
# --------------------------------------------------------------------------- #

_DEBUG_VISA_RE = re.compile(
    # Serial slot may be empty for FTDI chips with an un-programmed
    # EEPROM (the box scanner emits ``USB0::0x0403::0x6011::::INSTR``
    # in that case). Match the relaxed shape so backend detection
    # still works for serial-less probes; keep this in sync with
    # ``_VISA_RE`` in ``box/lager/debug/probes.py``.
    r'USB\d*::0x([0-9A-Fa-f]+)::0x[0-9A-Fa-f]+::[^:]*::INSTR',
    re.IGNORECASE,
)


# ``pin`` is overloaded by role; the label needs to track that so users
# don't read "Channel: 2" and assume the value is an FT4232H interface
# index when it's actually being interpreted as a USB serial by the
# UART dispatcher.
_PIN_LABEL_BY_ROLE = {
    "uart": "Pin/serial:",
    "debug": "Device:",
}


def _pin_label_for_role(role: str | None) -> str:
    return _PIN_LABEL_BY_ROLE.get(role or "", "Channel:")
# Keep these in sync with `_JLINK_VIDS` / `_OPENOCD_VIDS` in
# `box/lager/debug/probes.py`.
_DEBUG_JLINK_VIDS = {'1366'}
_DEBUG_OPENOCD_VIDS = {'0483', '2e8a', '0403', '0d28', '03eb', '15ba'}

_JLINK_EXTS = {'.jlinkscript', '.jlinkscriptfile'}
_OPENOCD_EXTS = {'.cfg', '.tcl', '.ocd'}

_BACKEND_JLINK = 'jlink'
_BACKEND_OPENOCD = 'openocd'

_FIELD_FOR_BACKEND = {
    _BACKEND_JLINK: 'jlink_script',
    _BACKEND_OPENOCD: 'openocd_config',
}
_BACKEND_LABEL = {
    _BACKEND_JLINK: 'J-Link script',
    _BACKEND_OPENOCD: 'OpenOCD config',
}


def _probe_backend_for_net(net: Any) -> Optional[str]:
    """Return ``'jlink'``/``'openocd'`` for *net*, or ``None`` if unknown.

    Mirrors ``box/lager/debug/probes.py::resolve_backend`` but never defaults
    to J-Link — callers want to know when the probe signal is absent so they
    can fall back to file sniffing without being misled by the default.
    """
    if not isinstance(net, dict):
        return None
    explicit = (net.get('debug_backend') or '').strip().lower()
    if explicit in (_BACKEND_JLINK, _BACKEND_OPENOCD):
        return explicit
    address = net.get('address') or ''
    m = _DEBUG_VISA_RE.match(str(address).strip())
    if not m:
        return None
    vid = m.group(1).lower().lstrip('0').zfill(4) or '0000'
    if vid in _DEBUG_OPENOCD_VIDS:
        return _BACKEND_OPENOCD
    if vid in _DEBUG_JLINK_VIDS:
        return _BACKEND_JLINK
    return None


def _sniff_script_backend(filename: str, content: bytes) -> Optional[str]:
    """Return ``'jlink'``/``'openocd'``/``None`` from filename + content.

    Extension is the dominant signal. Content sniff is only consulted when
    the extension is unrecognized (e.g. stdin or extensionless paths) and
    abstains when both/neither family of markers is present so we don't
    guess silently.
    """
    import os
    _, ext = os.path.splitext((filename or '').lower())
    if ext in _JLINK_EXTS:
        return _BACKEND_JLINK
    if ext in _OPENOCD_EXTS:
        return _BACKEND_OPENOCD
    try:
        head = content[:4096].decode('utf-8', errors='replace').lower()
    except Exception:
        return None
    openocd_markers = (
        'adapter driver', 'transport select', 'ftdi vid_pid',
        'source [find', 'target create', 'swj_newdap', 'dap create',
        'jtag newtap', 'flash bank',
    )
    jlink_markers = (
        'reset()', 'inittarget()', 'mem_writeu32', 'jlink_executecommand',
        'beforetargetreset', 'aftertargetreset', 'aftertargetdownload',
    )
    has_openocd = any(m in head for m in openocd_markers)
    has_jlink = any(m in head for m in jlink_markers)
    if has_openocd and not has_jlink:
        return _BACKEND_OPENOCD
    if has_jlink and not has_openocd:
        return _BACKEND_JLINK
    return None


def _choose_script_backend(
    *,
    explicit: Optional[str],
    probe: Optional[str],
    file: Optional[str],
) -> tuple[Optional[str], str, bool]:
    """Reconcile the three backend signals.

    Returns ``(backend, reason, mismatch)``:

    * ``backend`` is the chosen backend or ``None`` when undetermined.
    * ``reason`` is a one-line human explanation for status messages.
    * ``mismatch`` is True when probe and file both have a value and
      disagree; callers must surface a clear error so the user can pick
      a side with ``--backend``.
    """
    if explicit:
        return explicit, f"--backend {explicit} (explicit)", False
    signals = [(k, v) for k, v in (('probe', probe), ('file', file)) if v]
    if not signals:
        return None, (
            "no backend signal — pass --backend, or use a recognized "
            "file extension (.JLinkScript / .cfg / .tcl)"
        ), False
    values = {v for _k, v in signals}
    if len(values) == 1:
        chosen = next(iter(values))
        sources = '+'.join(k for k, _v in signals)
        return chosen, f"{chosen} (matched {sources})", False
    return None, (
        f"probe says '{probe}', file says '{file}' "
        "— pass --backend to override"
    ), True


_SCRIPT_SUFFIX = {"jlink_script": ".JLinkScript", "openocd_config": ".cfg"}


def _looks_like_encoded_script(raw: bytes) -> bool:
    """True when *raw* is base64 text that decodes to a text file.

    Only base64 characters, a whole number of 4-character groups, and a
    decoding that is readable text with more than one line: a real J-Link
    script or OpenOCD config never passes the first test, since it has
    spaces, braces and semicolons, and random base64 rarely decodes to text.
    """
    import base64
    import binascii
    text = b"".join(raw.split())
    if len(text) < 16 or len(text) % 4:
        return False
    try:
        decoded = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return False
    try:
        text_out = decoded.decode("utf-8")
    except UnicodeDecodeError:
        return False
    printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in text_out)
    return "\n" in text_out and printable >= 0.95 * len(text_out)


def _read_debug_script_input(script_path: str) -> tuple[str, bytes]:
    """Return ``(display_name, raw_bytes)`` for *script_path*.

    ``script_path == '-'`` reads from stdin as binary; otherwise reads the
    given path. Raises ``click.ClickException`` on read failure so the
    caller can render a consistent error.
    """
    import sys
    if script_path == '-':
        try:
            return ('<stdin>', sys.stdin.buffer.read())
        except Exception as e:
            raise click.ClickException(f"Failed to read script from stdin: {e}")
    try:
        with open(script_path, 'rb') as f:
            return (script_path, f.read())
    except FileNotFoundError:
        raise click.ClickException(f"Script file not found: {script_path}")
    except Exception as e:
        raise click.ClickException(f"Failed to read script file: {e}")


def _clear_other_script_field(
    target: dict, chosen_field: str,
) -> tuple[Optional[str], int]:
    """If the net has the *other* debug-script field set, delete it.

    Returns ``(cleared_field, decoded_byte_count)`` or ``(None, 0)`` when
    nothing was cleared. ``decoded_byte_count`` is the size of the
    base64-decoded content, or ``-1`` if it couldn't be decoded.
    """
    import base64
    other = 'openocd_config' if chosen_field == 'jlink_script' else 'jlink_script'
    if not target.get(other):
        return (None, 0)
    try:
        n = len(base64.b64decode(target[other]))
    except Exception:
        n = -1
    del target[other]
    return (other, n)


def _serial_from_visa_address(address) -> str:
    """Extract the USB serial segment from a VISA-style address.

    Returns ``""`` for non-VISA strings. Used by the UART dedup pass to
    recognise legacy saved nets where the ``pin`` field stores the USB
    serial (pre-multi-tty enumeration) rather than a ``/dev/tty*`` path.
    """
    if not address:
        return ""
    m = _VISA_SERIAL_RE.match(str(address).strip())
    return m.group(1).strip() if m else ""


# An instrument whose role is one net with no channel at all -- a scope net,
# which stands for the whole unit rather than any of its inputs -- declares an
# empty channel list. Expanded to a single pin-less entry: expanding to nothing
# would hide the net, and expanding to channel 1 would save it with a pin, at
# which point it is indistinguishable from the first channel and the box's
# migration reads it back as one.
CHANNEL_LESS = ""


def expand_channels(channels):
    """The nets a role offers, one per channel, or one with no channel."""
    return list(channels) if channels else [CHANNEL_LESS]


_SINGLE_CHANNEL_INST = {
    "Keithley_2281S": ("battery", "power-supply"),
    "EA_PSB_10060_60": ("solar", "power-supply"),
    "EA_PSB_10080_60": ("solar", "power-supply"),
    # Custom serial instrument (DEVICE_CATALOG single_channel=True): only one
    # net may reference the instrument at its serial:// address.
    "Rigol_DP711": ("power-supply",),
}

# Saved nets must carry the scanner-vocabulary role string verbatim — the
# instrument CLIs (validate_net_exists), the box dispatchers (ensure_role)
# and NetType.from_role all match it EXACTLY. ``nets add`` historically
# accepted the short tokens below and saved them as-is, producing nets that
# listed fine but could never be driven ("Net 'x' is a 'supply' net, not
# 'power-supply'"). The tokens stay accepted as input aliases and are
# normalized before any validation or save.
_ROLE_ALIASES = {
    "supply": "power-supply",
    "batt": "battery",
}


def _canonical_role(role: str) -> str:
    """Map a user-typed role token to the canonical saved-role string."""
    return _ROLE_ALIASES.get(role, role)


# Instrument names are persisted verbatim in every saved net record, so a
# corrected spelling in the scanner tables leaves the OLD string on disk on
# every box provisioned before the fix. The lookups below are exact-key
# (INSTRUMENT_NET_MAP, _SINGLE_CHANNEL_INST, _MODE_EXCLUSIVE_INST), and a
# saved net whose instrument no longer matches a table key silently loses the
# restriction that key carried -- it does not fail loudly. Normalizing on the
# way in keeps a fleet's existing records working without a migration.
#
# Keep in sync with SUPPORTED_USB / CHANNEL_MAPS in the box's usb_scanner.py:
# renaming a key there means adding the old spelling here.
_INSTRUMENT_ALIASES = {
    # Spelled with a zero where the letter O belongs. The instrument is the
    # MSO5204, as rigol_mso5000_defines.py and the docs both have it.
    "Rigol_MS05204": "Rigol_MSO5204",
}


def canonical_instrument(instrument):
    """Map a legacy instrument spelling to the canonical scanner-table key."""
    if not instrument:
        return instrument
    return _INSTRUMENT_ALIASES.get(instrument, instrument)


# Pins whose rejection has a better answer than "pick another channel". On a
# U3 these four are the fixed high-voltage analog inputs, so a user reaching
# for gpio there wants an adc net on the SAME physical pins, under the name
# they carry in analog mode. The scanner stopped advertising them as gpio
# (box/lager/http_handlers/usb_scanner.py), and this is what turns the
# resulting rejection into a next step rather than a dead end. Raw DIO
# numbers are included because the U3 drivers accept either spelling.
_U3_HV_PINS = {"FIO0", "FIO1", "FIO2", "FIO3", "0", "1", "2", "3",
               # The spans a user reaches for after reading the T7's docs.
               "FIO0-FIO3", "FIO1-FIO3", "FIO0-FIO1", "FIO2-FIO3"}
# Roles whose channels are digital lines, so a high-voltage pin is wrong for
# every one of them. adc is deliberately absent: FIO0-FIO3 are exactly where
# an adc net belongs.
_U3_DIGITAL_ROLES = {"gpio", "spi", "i2c"}


def _channel_rejection_hint(instrument, role, channel):
    """An extra line for channel rejections that have a specific remedy.

    Returns None when the generic "here are the valid channels" line is the
    whole story, which is the case for every instrument but the U3.
    """
    if (canonical_instrument(instrument) == "LabJack_U3"
            and role in _U3_DIGITAL_ROLES
            and str(channel).upper() in _U3_HV_PINS):
        if role == "gpio":
            return (
                "FIO0-FIO3 on a LabJack U3 are fixed high-voltage analog "
                "inputs and are never digital I/O. Read them with an adc net "
                "on AIN0-AIN3, the same physical pins."
            )
        usable = "FIO4-FIO7" if role == "spi" else "FIO6-FIO7"
        return (
            f"FIO0-FIO3 on a LabJack U3 are fixed high-voltage analog inputs "
            f"and are never digital I/O, so they cannot carry a {role} net. "
            f"Use {usable}. (Those pins are readable as an adc net on "
            f"AIN0-AIN3, the same physical pins.)"
        )
    return None


# Chips that can run in exactly one mode at a time, across ALL roles. The
# canonical case is the FT232H: one physical channel, hardware-multiplexed
# between MPSSE (spi/i2c/gpio/debug) and async-serial (uart). Once the user
# claims any role on one of these chips, the other roles must disappear
# from the "add nets" menu. Multi-channel FTDIs (FT2232H, FT4232H) are NOT
# in this set — they get one role per channel via the @A/@B/... suffix.
_MODE_EXCLUSIVE_INST = {"FTDI_FT232H"}
# Allowed roles per instrument, in the canonical saved-role vocabulary.
# User input goes through _canonical_role() before being checked against
# this table, so the legacy "supply"/"batt" tokens still work as input.
INSTRUMENT_NET_MAP: dict[str, list[str]] = {
    # supply
    "Rigol_DP811": ["power-supply"],
    "Rigol_DP821": ["power-supply"],
    "Rigol_DP831": ["power-supply"],
    "Rigol_DP832": ["power-supply"],
    # DP711: RS-232-only, surfaced via a custom-device assignment (serial://
    # address) rather than USB enumeration. Roles mirror
    # box/lager/devices/catalog.py — same catalog-data duplication tech debt
    # as the scanner's SUPPORTED_USB tables.
    "Rigol_DP711": ["power-supply"],
    "EA_PSB_10080_60": ["power-supply", "solar"],
    "EA_PSB_10060_60": ["power-supply", "solar"],
    "KEYSIGHT_E36233A": ["power-supply"],
    "KEYSIGHT_E36312A": ["power-supply"],
    "KEYSIGHT_E36313A": ["power-supply"],
    "Siglent_SPD1168X": ["power-supply"],

    # battery
    "Keithley_2281S": ["battery", "power-supply"],

    # watt-meter / energy-analyzer
    # Names mirror the box scanner (box/lager/http_handlers/usb_scanner.py)
    # so `lager nets add` accepts the same roles the scanner advertises for
    # these instruments.
    "Joulescope_JS220": ["watt-meter", "energy-analyzer"],
    "Nordic_PPK2": ["watt-meter", "energy-analyzer"],
    "Nordic_nRF_Sniffer": ["ble-sniffer"],
    "Yocto_Watt": ["watt-meter"],

    # scope
    "Rigol_MSO5204": ["scope", "scope-channel", "logic"],
    "Rigol_DS1000Z": ["scope", "scope-channel"],
    "Picoscope_2000": ["scope", "scope-channel"],
    # Every PicoScope other than the 2204A/2205A, which the scanner matches by
    # Pico's vendor id rather than per model.
    "Picoscope": ["scope", "scope-channel"],

    # adc / gpio / dac / spi
    "LabJack_T7": ["gpio", "adc", "dac", "spi", "i2c"],
    # U3-HV and U3-LV share one product id, so this entry is the family;
    # the box-side driver reads the variant from the device. spi/i2c run over
    # the Exodriver's low-level commands rather than LJM, and only on the
    # digital lines -- a U3-HV's FIO0-FIO3 are fixed analog, which
    # _channel_rejection_hint explains at the point of rejection.
    "LabJack_U3": ["gpio", "adc", "dac", "spi", "i2c"],
    "MCC_USB-202": ["adc", "dac", "gpio"],
    "Aardvark": ["spi", "i2c", "gpio"],
    "FTDI_FT232H": ["spi", "i2c", "gpio", "debug", "uart"],
    # FT2232H / FT4232H carry the new multi-channel debug role plus UART.
    # The OpenOCD backend reads the FTDI interface index off the net's
    # device field (``STM32F4x@A``); single-channel FTDIs default to A.
    "FTDI_FT2232H": ["spi", "i2c", "gpio", "debug", "uart"],
    # The FT4232H's MPSSE roles were absent because the GPIO/I2C/SPI drivers
    # could only ever open interface A of an FT232H. They address the part
    # and the channel now (params.interface, "A"-"D"), so the roles its
    # siblings already advertised apply here too.
    "FTDI_FT4232H": ["spi", "i2c", "gpio", "debug", "uart"],

    # debug — J-Link family
    "J-Link": ["debug"],
    "J-Link_Plus": ["debug"],
    "Flasher_ARM": ["debug"],
    "J-Link_Flasher_Pro": ["debug"],
    "J-Link_Base_Compact": ["debug"],
    "J-Link_OB": ["debug"],
    "J-Link_OB_2VCOM": ["debug"],
    # debug — OpenOCD-backed probes
    "Olimex_ARM-USB-OCD-H": ["debug"],
    "Olimex_ARM-USB-TINY-H": ["debug"],
    "Olimex_ARM-USB-OCD": ["debug"],
    "Olimex_ARM-USB-TINY": ["debug"],
    "STLink_v2": ["debug"],
    "STLink_v2_1": ["debug"],
    "STLink_v3_Mini": ["debug"],
    "STLink_v3": ["debug"],
    "STLink_v3_2VCP": ["debug"],
    "RP2040_Picoprobe": ["debug"],
    "Atmel_EDBG": ["debug"],
    "DAPLink": ["debug"],

    # usb
    "Acroname_8Port": ["usb"],
    "Acroname_4Port": ["usb"],
    "YKUSH_Hub": ["usb"],
    "YKUSH3_Hub": ["usb", "gpio"],
    "Plugable_USB_Hub": ["usb"],

    # eload
    "Rigol_DL3021": ["eload"],
    "GWInstek_PEL3000": ["eload"],

    # dmm
    "Siglent_SDM3065X": ["dmm"],

    # webcam
    "Logitech_BRIO_HD": ["webcam", "audio"],
    "Logitech_BRIO": ["webcam", "audio"],
    "Logitech_BRIO_4K_Stream": ["webcam", "audio"],
    "Logitech_4K_Pro": ["webcam"],
    "Logitech_C930e": ["webcam"],
    "Logitech_C925e": ["webcam"],
    "Logitech_C922_Pro": ["webcam"],
    "Logitech_C920": ["webcam"],
    "Logitech_C615": ["webcam"],
    "Logitech_C270": ["webcam"],
    "Logitech_StreamCam": ["webcam"],
    "ELP_Global_Shutter_AR0234": ["webcam"],
    "IPEVO_V4K_PRO": ["webcam"],
    "UVC_Camera": ["webcam"],

    # (robot) arm
    "Rotrix_Dexarm": ["arm"],

    # watt-meter
    "Yocto_Watt": ["watt-meter"],

    # thermocouple
    "Phidget": ["thermocouple"],

    # hsm
    "YubiHSM_2": ["hsm"],

    # uart
    "Prolific_USB_Serial": ["uart"],
    "SiLabs_CP210x": ["uart"],
    "FTDI_FT232R": ["uart"],
    "ESP32_JTAG_Serial": ["uart"],
}

# --------------------------------------------------------------------------- #
# LabJack custom pin selection for i2c / spi nets.                             #
#                                                                              #
# The LabJack T7 can run its built-in I2C/SPI masters on any DIO pin           #
# (FIO0-7 = DIO 0-7, EIO0-7 = 8-15, CIO0-3 = 16-19, MIO0-2 = 20-22). The box   #
# dispatchers already honour explicit pin numbers in the net record's          #
# ``params`` dict; these helpers let ``nets add`` populate that dict instead   #
# of forcing the hardcoded FIO0-FIO3 / FIO4-FIO5 defaults. Pin name parsing    #
# is shared with the TUI pin-picker via labjack_pins.py.                       #
# --------------------------------------------------------------------------- #

from . import labjack_pins as _lj

# Instruments whose spi/i2c masters run on selectable DIO lines, so the
# --cs/--sck/--mosi/--miso/--sda/--scl options mean something. The U3 is
# here as well as the T7: its UD drivers take pin numbers the same way.
_LJ_INSTRUMENT_NAMES = {"labjack_t7", "labjack", "t7",
                        "labjack_u3", "u3"}


# A U3's digital lines stop at CIO3 = DIO19; it has no MIO block at all. The
# T7 goes to MIO2 = DIO22. Kept in step with MAX_DIO in
# box/lager/io/labjack_ud_handle.py, which is what actually refuses the pin --
# without this the CLI would accept MIO0 for a U3 and let it fail later, on the
# box, at the first transaction.
_U3_MAX_DIO = 19
# FIO0-FIO3 on a U3-HV are fixed analog inputs, and the UD drivers refuse
# them for every U3 (labjack_ud_i2c.py / labjack_ud_spi.py), because the
# CLI cannot tell an HV from an LV. Refusing them here reports that at
# `nets add` instead of at the first transfer.
_U3_MIN_DIGITAL_DIO = 4


def _parse_labjack_pin(value: str, signal: str, instrument: str = "") -> int:
    """Convert a pin name (FIO4/EIO0/CIO1/MIO2) or DIO number to a DIO int."""
    is_u3 = canonical_instrument(instrument) == "LabJack_U3" if instrument else False
    dio = _lj.try_parse_pin(value)
    if dio is None or (is_u3 and not _U3_MIN_DIGITAL_DIO <= dio <= _U3_MAX_DIO):
        if is_u3:
            fixes = ["Use a pin name (FIO4-FIO7, EIO0-EIO7, CIO0-CIO3) or a "
                     "DIO number 4-19. A U3 has no MIO pins, and its FIO0-FIO3 "
                     "are analog inputs."]
        else:
            fixes = ["Use a pin name (FIO0-FIO7, EIO0-EIO7, CIO0-CIO3, "
                     "MIO0-MIO2) or a DIO number 0-22."]
        raise LagerError(f"Invalid LabJack pin '{value}' for {signal}.",
                         fixes=fixes)
    return dio


def _labjack_pin_name(dio: int) -> str:
    """Convert a DIO number back to its canonical LabJack pin name."""
    return _lj.pin_name(dio)


# Signal name -> params key used by the box dispatchers.
_I2C_PIN_PARAMS = {"sda": "sda_pin", "scl": "scl_pin"}
_SPI_PIN_PARAMS = {"cs": "cs_pin", "sck": "clk_pin", "mosi": "mosi_pin", "miso": "miso_pin"}


def _build_custom_pin_config(role: str, instrument: str, pin_opts: dict) -> Optional[dict]:
    """Validate ``--sda/--scl/--cs/--sck/--mosi/--miso`` and build the net's
    pin summary + params.

    Returns ``None`` when no pin option was given. Otherwise returns
    ``{"pin": <label>, "params": {...}}`` or raises LagerError.
    """
    given = {k: v for k, v in pin_opts.items() if v is not None}
    if not given:
        return None

    opts_str = ", ".join(f"--{k}" for k in given)
    if instrument.lower() not in _LJ_INSTRUMENT_NAMES:
        raise LagerError(
            f"Pin options ({opts_str}) are only supported for LabJack nets; "
            f"'{instrument}' uses fixed hardware pins."
        )

    if role == "i2c":
        expected, params_map, optional = {"sda", "scl"}, _I2C_PIN_PARAMS, set()
    elif role == "spi":
        expected, params_map, optional = {"cs", "sck", "mosi", "miso"}, _SPI_PIN_PARAMS, {"cs"}
    else:
        raise LagerError(
            f"Pin options ({opts_str}) only apply to i2c or spi nets, not '{role}'."
        )

    wrong = set(given) - expected
    if wrong:
        raise LagerError(
            f"Option(s) {', '.join('--' + w for w in sorted(wrong))} do not "
            f"apply to {role} nets. {role} nets use: "
            f"{', '.join('--' + e for e in sorted(expected))}."
        )
    missing = expected - set(given) - optional
    if missing:
        hint = " (--cs is optional: omit it for 3-pin SPI with manual chip select)" \
            if role == "spi" else ""
        raise LagerError(
            f"Missing pin option(s) for {role}: "
            f"{', '.join('--' + m for m in sorted(missing))}. "
            f"Specify all pins when customizing{hint}."
        )

    # Parse in display order so the label is stable.
    order = ["sda", "scl"] if role == "i2c" else ["cs", "sck", "mosi", "miso"]
    params: dict[str, int] = {}
    label_parts: list[str] = []
    seen: dict[int, str] = {}
    for signal in order:
        if signal not in given:
            continue
        dio = _parse_labjack_pin(given[signal], signal.upper(), instrument)
        if dio in seen:
            raise LagerError(
                f"Pin {_labjack_pin_name(dio)} is assigned to both "
                f"{seen[dio]} and {signal.upper()}; each signal needs its own pin."
            )
        seen[dio] = signal.upper()
        params[params_map[signal]] = dio
        label_parts.append(f"{signal.upper()}:{_labjack_pin_name(dio)}")

    return {"pin": " ".join(label_parts), "params": params}


# FTDI channels each part has, and the subset with an MPSSE engine, by scanner
# instrument name. The box refuses a bad channel when the net first opens
# (_PRODUCT_CHANNELS / _PRODUCT_MPSSE_CHANNELS in box/lager/util/ftdi_url.py);
# checking here moves that refusal to `nets add`, where the user can act on it.
# test_nets_add_ftdi_interface.py loads ftdi_url.py and asserts the two agree.
_FTDI_CHANNELS = {"FTDI_FT232H": "A", "FTDI_FT2232H": "AB", "FTDI_FT4232H": "ABCD"}
_FTDI_MPSSE_CHANNELS = {"FTDI_FT232H": "A", "FTDI_FT2232H": "AB", "FTDI_FT4232H": "AB"}
_FTDI_INTERFACE_ROLES = ("gpio", "i2c", "spi")


def _normalize_ftdi_interface(value) -> str:
    """Channel letter for a stored or typed interface; None and "" mean A.

    Takes the vocabulary the box drivers take (``A``-``D``, ``@B``, ``0``-``3``),
    so a net saved by hand with ``"interface": 1`` compares equal to one added
    with ``--interface B``. Any other value comes back upper-cased and can only
    ever equal itself.
    """
    if value is None:
        return "A"
    text = str(value).strip().lstrip("@").upper()
    if not text:
        return "A"
    if text in ("0", "1", "2", "3"):
        return "ABCD"[int(text)]
    return text


def _ftdi_interface_params(role: str, instrument: str,
                           interface: Optional[str]) -> Optional[dict]:
    """Validate ``--interface`` and return the params it adds, or None."""
    if interface is None:
        return None
    letter = interface.upper()
    part = canonical_instrument(instrument)
    channels = _FTDI_CHANNELS.get(part)
    if channels is None:
        raise LagerError(
            f"--interface applies only to FTDI FT232H, FT2232H and FT4232H "
            f"nets, not to '{instrument}'."
        )
    if role not in _FTDI_INTERFACE_ROLES:
        fixes = []
        if role == "debug":
            fixes.append(f"For a debug net, add the channel to the device name, "
                         f"for example STM32F4x@{letter}.")
        raise LagerError(
            f"--interface applies only to gpio, i2c and spi nets, not to a "
            f"{role} net.",
            fixes=fixes,
        )
    allowed = channels if role == "gpio" else _FTDI_MPSSE_CHANNELS[part]
    if letter not in allowed:
        reason = ""
        if letter in channels:
            reason = (f" I2C and SPI need an MPSSE engine, and channel {letter} "
                      f"has none. A gpio net can use channel {letter}.")
        raise LagerError(
            f"{instrument} has no channel {letter} for a {role} net. "
            f"Channels for {role}: {', '.join(allowed)}.{reason}"
        )
    return {"interface": letter}


def _labjack_claimed_pins(saved_nets: list, address: str) -> dict[str, tuple[str, str]]:
    """Map DIO pin name -> (net name, role) for LabJack nets saved at *address*.

    Best-effort: covers gpio nets (pin field is the DIO name), the default
    spi/i2c pin strings, and custom params-based spi/i2c nets. Used only to
    warn about overlaps, never to block.
    """
    claimed: dict[str, tuple[str, str]] = {}

    def claim(dio: int, net: dict) -> None:
        claimed.setdefault(
            _labjack_pin_name(dio), (net.get("name", "?"), net.get("role", "?"))
        )

    for net in saved_nets:
        if net.get("address") != address:
            continue
        if str(net.get("instrument", "")).lower() not in _LJ_INSTRUMENT_NAMES:
            continue
        role = net.get("role", "")
        pin_field = str(net.get("pin", "") or "")
        params = net.get("params") or {}

        if role == "gpio":
            try:
                claim(_parse_labjack_pin(pin_field, "GPIO"), net)
            except LagerError:
                pass
        elif role == "spi":
            if pin_field == "FIO0-FIO3":
                for dio in (0, 1, 2, 3):
                    claim(dio, net)
            elif pin_field == "FIO1-FIO3":
                for dio in (1, 2, 3):
                    claim(dio, net)
            else:
                for key in _SPI_PIN_PARAMS.values():
                    if isinstance(params.get(key), int):
                        claim(params[key], net)
        elif role == "i2c":
            m = re.fullmatch(r"FIO(\d+)-FIO(\d+)", pin_field)
            if m:
                claim(int(m.group(1)), net)
                claim(int(m.group(2)), net)
            else:
                for key in _I2C_PIN_PARAMS.values():
                    if isinstance(params.get(key), int):
                        claim(params[key], net)

    return claimed


def _resolve_box(ctx: click.Context, box_opt: Optional[str] = None, *,
                 read_only: bool = False) -> str:
    """
    Resolve box precedence:
    1. explicit --box given to this sub-command (check local boxes first)
    2. --box passed to the *parent* ("nets …") command (check local boxes first)
    3. get_default_box(ctx) (automatically resolves local box names)

    The box lock is checked however the box was named. It used to be checked
    only for a saved box name, so a raw IP or the default box let `nets delete`
    and friends run under another holder's lock. A read-only subcommand
    (`read_only=True`: list, show, show-script) is not refused; it prints a
    note naming the holder and proceeds.
    """
    import ipaddress
    from ...box_storage import _check_box_lock, explicit_box_option, get_box_ip

    def _warn_version_skew(ip, name):
        # `lager nets` is :9000-only; warn (once per process) before a
        # command against an old box image hard-fails. Fails open.
        try:
            from ...core.version_skew import check_and_warn
            check_and_warn(ip, name)
        except Exception:
            pass

    target_box = explicit_box_option(ctx, box_opt)

    if target_box is not None:
        # Check if this is a local box name first
        local_ip = get_box_ip(target_box)
        if local_ip:
            _check_box_lock(local_ip, target_box, read_only=read_only)
            _warn_version_skew(local_ip, target_box)
            return local_ip

        # Check if it looks like an IP address
        try:
            ipaddress.ip_address(target_box)
            is_ip = True
        except ValueError:
            is_ip = False
        if is_ip:
            # It's a valid IP address, use it directly
            _check_box_lock(target_box, None, read_only=read_only)
            _warn_version_skew(target_box, None)
            return target_box
        # Not a valid IP and not in local boxes
        from ...box_storage import box_not_found_error
        raise box_not_found_error(target_box)

    # get_default_box already handles local box resolution
    resolved = get_default_box(ctx)
    default_name = os.getenv('LAGER_BOX') or getattr(ctx.obj, 'default_box', None)
    _check_box_lock(resolved, default_name, read_only=read_only)
    _warn_version_skew(resolved, None)
    return resolved


def _channel_display(rec):
    """Channel column value for one net record.

    Boxes annotate uart nets that carry a durable identity with `live_path` —
    the node the device owns right now — which can differ from the stored pin
    after a USB re-enumeration. Show reality when the box provides it
    (live_path=None means the device is currently unplugged); records without
    the field (older boxes, non-uart roles) show the stored pin as before.
    A custom net has no pin, so it shows its params (``uart_net=UART_1``).
    """
    pin = rec.get("pin", "") or ""
    if not pin and str(rec.get("instrument", "")).startswith("custom:"):
        params = rec.get("params") or {}
        return ", ".join(f"{k}={v}" for k, v in params.items())
    if rec.get("role") == "uart" and "live_path" in rec:
        live = rec.get("live_path")
        if live:
            return live
        return f"{pin} (disconnected)" if pin else "(disconnected)"
    return pin


def _display_table(
    records,
    state_map: dict[str, str | None] | None = None,
    reason_map: dict[str, str] | None = None,
    code_map: dict[str, str] | None = None,
):
    """Render the grouped net table.

    When *state_map* is provided an extra **State** column is inserted
    after Channel showing the brief live state for each net (or ``–``
    when unknown).

    *reason_map* carries the box's explanation for each ``–``. Those go in a
    footnote rather than the column: the strings are too long for a cell, and
    a bare ``–`` used to mean three unrelated things with no way to tell which
    (issue #196).
    """

    if not records:
        click.secho("No saved nets found.", fg="yellow")
        return

    show_state = state_map is not None

    # ----- group records by instrument|address ------------------------------
    by_instrument: dict[str, list[dict]] = {}
    for rec in records:
        instrument = rec.get("instrument", "") or ""
        address = rec.get("address", "") or ""
        key = f"{instrument}|{address}"
        by_instrument.setdefault(key, []).append(rec)

    # ----- check which optional columns are needed -------------------------
    has_any_script = any(rec.get("jlink_script") for rec in records)
    has_any_openocd = any(rec.get("openocd_config") for rec in records)

    # ----- gather all rows for column width computation --------------------
    headers = ["Name", "Net Type", "Channel"]
    if show_state:
        headers.append("State")
    if has_any_script:
        headers.append("Script")
    if has_any_openocd:
        headers.append("OpenOCD")
    all_rows = []
    grouped_rows: list[tuple[str, list[list[str]]]] = []

    for key in sorted(by_instrument.keys(), key=_natural_sort_key):
        instrument, addr = key.split("|", 1)
        # "Rigol_DP821" reads better as "Rigol DP821", but "custom:probe_test"
        # names a driver type the user types, so show it as is.
        display_name = instrument if instrument.startswith("custom:") \
            else instrument.replace("_", " ")
        if addr and addr != "NA":
            group_label = (display_name, f" [{addr}]")
        else:
            group_label = (display_name, "")

        nets = sorted(
            by_instrument[key],
            key=lambda r: (r.get("role", ""), _natural_sort_key(r.get("name", ""))),
        )
        rows = []
        for rec in nets:
            row = [
                rec.get("name", ""),
                rec.get("role", ""),
                _channel_display(rec),
            ]
            if show_state:
                brief = state_map.get(rec.get("name", ""))
                row.append(brief if brief else "–")
            if has_any_script:
                row.append("yes" if rec.get("jlink_script") else "")
            if has_any_openocd:
                row.append("yes" if rec.get("openocd_config") else "")
            rows.append(row)
        all_rows.extend(rows)
        grouped_rows.append((group_label, rows))

    # ----- compute column widths --------------------------------------------
    term_w = shutil.get_terminal_size((120, 24)).columns
    min_w = [8, 10, 7]
    if show_state:
        min_w.append(5)
    if has_any_script:
        min_w.append(6)
    if has_any_openocd:
        min_w.append(7)
    col_w = [
        max(min_w[i], len(headers[i]), max(len(str(r[i])) for r in all_rows))
        for i in range(len(headers))
    ]

    # ----- helper to format one row -----------------------------------------
    def fmt(row):
        return "  ".join(f"{row[i]:<{col_w[i]}}" for i in range(len(col_w)))

    # ----- output ------------------------------------------------------------
    total_width = sum(col_w) + 2 * (len(col_w) - 1)
    separator_width = min(total_width, term_w)

    indent = "    "
    click.echo(indent + fmt(headers))
    click.echo("=" * (separator_width + len(indent)))

    for i, (group_label, rows) in enumerate(grouped_rows):
        if i > 0:
            click.echo()
        label_bold, label_rest = group_label
        click.secho(label_bold, bold=True, nl=False)
        click.echo(label_rest)
        for j, row in enumerate(rows):
            is_last = j == len(rows) - 1
            prefix = "└── " if is_last else "├── "
            click.echo(prefix, nl=False)
            click.secho(f"{row[0]:<{col_w[0]}}", bold=True, nl=False)
            click.echo("  " + "  ".join(f"{row[i]:<{col_w[i]}}" for i in range(1, len(col_w))))

    _print_state_reasons(records, reason_map, code_map)


# Roles with no live probe report no state by design (uart, spi, i2c, ...).
# That is not a problem and must not be listed as one, or the footnote is noise
# on every bench and stops being read.
_EXPECTED_NO_STATE_REASON = "no probe for role"

# What a classification means for the person reading the footnote, and how
# loudly to say it. Only "go and look at the hardware" is red; the others are
# usually a bench in a normal state or a net pointing at the wrong device.
#
# Looked up with .get() and ALWAYS optional -- a newer box can send a code this
# CLI has never heard of, and the box's own `reason` already says everything
# needed. A KeyError here would crash the exact command someone runs when
# something is already broken.
_REASON_CODE_NOTES = {
    "hub-unreachable": (
        "the hub is on the USB bus but will not answer. That is hardware:\n"
        "    check its power and upstream cable. Restarting box services\n"
        "    will not help.",
        "red",
    ),
    "hub-absent": (
        "the hub is not on the USB bus at all -- unplugged, or its\n"
        "    upstream port is off.",
        "yellow",
    ),
    "hub-serial-mismatch": (
        "hubs are on the bus but none has the serial this net names.\n"
        "    Check the net's address.",
        "yellow",
    ),
    "hub-skipped": (
        "this hub was not probed: slower instruments consumed the box's\n"
        "    state budget first. The hub itself may be fine -- reading it on\n"
        "    its own will answer.",
        "yellow",
    ),
}


def _print_state_reasons(
    records,
    reason_map: dict[str, str] | None,
    code_map: dict[str, str] | None = None,
) -> None:
    """Explain the ``–`` cells, grouped by reason.

    Only unexpected ones: a role with no probe is normal. Silent when the box
    sent no reasons at all, which is what an older box does.

    ``code_map`` only ever adds a remedy line under a group. The box's
    ``reason`` is always printed and always self-sufficient, so an older box
    that sends no codes, or a newer one sending a code this CLI does not know,
    both render exactly as they did before.
    """
    if not reason_map:
        return

    by_reason: dict[str, list[str]] = {}
    for rec in records:
        name = rec.get("name", "")
        reason = reason_map.get(name)
        if not reason or reason == _EXPECTED_NO_STATE_REASON:
            continue
        by_reason.setdefault(reason, []).append(name)

    if not by_reason:
        return

    code_map = code_map or {}
    click.echo()
    click.secho("Nets reporting no state:", bold=True, err=True)
    for reason in sorted(by_reason):
        names = by_reason[reason]
        click.echo(f"    {', '.join(names)}: {reason}", err=True)
        # One remedy per group, not per net: four dead nets on one hub are one
        # fault, and printing the same sentence four times buries it.
        codes = {code_map.get(n) for n in names}
        note = _REASON_CODE_NOTES.get(codes.pop()) if len(codes) == 1 else None
        if note:
            text, colour = note
            click.secho(f"    -> {text}", fg=colour, err=True)
    if any(r == "deadline" for r in by_reason):
        click.secho(
            "    Note: 'deadline' is the box's budget for probing every\n"
            "    instrument, shared across all of them. It expiring does not\n"
            "    on its own mean this instrument is slow.",
            fg="yellow", err=True,
        )


# Description fields a saved net may still carry. Lager no longer sets or
# shows them, but the box keeps them for the control plane, which syncs them
# through GET/PUT /nets/<name>/metadata until it moves to the bench files.
# They are left out of everything the CLI prints, and never stripped from a
# record written back to the box.
_DESCRIPTION_FIELDS = ("purpose", "notes", "tags", "dut_connection",
                       "test_hints", "metadata_timestamps")


def _without_descriptions(record):
    """A copy of a saved net without its description fields."""
    if not isinstance(record, dict):
        return record
    return {k: v for k, v in record.items() if k not in _DESCRIPTION_FIELDS}


def _list_nets(ctx: click.Context, box: str, as_json: bool = False) -> None:
    """
    Fetch nets over HTTP and print the table, or the records as JSON.

    The JSON records are the box's own, less the description fields the box
    still stores for the control plane (see ``_without_descriptions``).
    """
    records = _fetch_saved_nets(ctx, box)
    if as_json:
        records = [_without_descriptions(r) for r in records]
        from ...output import echo_json, emit
        from ...box_storage import get_box_name_by_ip
        # `box` is the resolved IP; name the box the way `hello --json` does.
        emit({"box": get_box_name_by_ip(box) or box, "ip": box, "nets": records})
        return
    _display_table(records)

def _save_nets_batch(ctx: click.Context, box: str, nets_data: List[dict]) -> None:
    """
    Save multiple nets with one PUT /nets/<name> per record.
    """
    if not nets_data:
        return

    saved_count = 0
    for net_data in nets_data:
        try:
            _save_net_http(ctx, box, net_data)
            saved_count += 1
        except (SystemExit, Exception):  # ctx.exit raises Exit/SystemExit
            click.secho(
                f"Failed to save net '{net_data.get('name', 'unknown')}'.",
                fg="red", err=True)

    if saved_count == len(nets_data):
        click.secho(f"Successfully saved {saved_count} nets on box {box}.", fg="green")
    else:
        click.secho(
            f"Successfully saved {saved_count} of {len(nets_data)} nets on box {box}.",
            fg="green")
        ctx.exit(1)

# --------------------------------------------------------------------------- #
# Top-level group                                                             #
# --------------------------------------------------------------------------- #
class _NetsGroup(NetGroupHelpMixin, click.Group):
    """nets operates on all saved nets, so its usage matches the net-style
    ``[COMMAND] --box [BOX_NAME]`` convention but without a NET_NAME."""

    net_takes_netname = False


@click.group(
    name="nets",
    cls=_NetsGroup,
    invoke_without_command=True,
    help="List and manage saved nets",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print the saved nets as one JSON object.")
@click.pass_context
def nets(ctx: click.Context, box: str | None, as_json: bool) -> None:  # noqa: D401
    """
    If no sub-command is supplied, default to "list".
    """
    if ctx.invoked_subcommand is None:
        from ...output import wants_json
        _list_nets(ctx, _resolve_box(ctx, box, read_only=True), as_json=wants_json(as_json))


# --------------------------------------------------------------------------- #
# Sub-commands                                                                #
# --------------------------------------------------------------------------- #

@nets.command("delete", help="Delete one saved net by name and type")
@click.argument("name")
@click.argument("net_type")
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def delete_cmd(
    ctx: click.Context, name: str, net_type: str, box: str | None, yes: bool
) -> None:
    # Accept the same legacy role tokens nets-add does ("supply", "batt").
    net_type = _canonical_role(net_type)
    resolved_box = _resolve_box(ctx, box)
    recs = _fetch_saved_nets(ctx, resolved_box)

    # Canonicalize BOTH sides of the role match: boxes hold legacy nets saved
    # with the raw short tokens ("supply"/"batt"), and those are exactly the
    # nets users most need to delete (they can't be driven). The box-side
    # delete is exact-match, so pass the record's stored role, not our token.
    match = [r for r in recs if r.get("name") == name
             and _canonical_role(r.get("role", "")) == net_type]
    if not match:
        click.secho(f"Net '{name}' ({net_type}) not found on {resolved_box}.", fg="yellow")
        ctx.exit(1)

    if not yes and not click.confirm(
        f"Delete net '{name}' ({net_type}) on box {resolved_box}?"
    ):
        click.secho("Aborted.", fg="yellow")
        return

    _box_request(ctx, resolved_box, "DELETE", f"/nets/{_quote(name, safe='')}",
                 params={"role": match[0].get("role", net_type)})
    _forget_cached_debug_nets(resolved_box)
    click.secho(f"Deleted '{name}' ({net_type}) on box {resolved_box}.", fg="green")


@nets.command("delete-all", help="Dangerous – delete every saved net")
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def delete_all_cmd(ctx: click.Context, box: str | None, yes: bool) -> None:
    resolved_box = _resolve_box(ctx, box)

    if not yes and not click.confirm(
        f"Delete ALL saved nets on box {resolved_box}? This cannot be undone."
    ):
        click.secho("Aborted.", fg="yellow")
        return

    _box_request(ctx, resolved_box, "DELETE", "/nets")
    _forget_cached_debug_nets(resolved_box)
    click.secho(f"Deleted all nets on box {resolved_box}.", fg="green")


@nets.command("tui", help="Launch the interactive Net-Manager TUI")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def tui_cmd(ctx: click.Context, box: str | None) -> None:
    launch_tui(ctx, _resolve_box(ctx, box))


@nets.command("rename", help="Rename a saved net")
@click.argument("name")
@click.argument("new_name")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def rename_cmd(
    ctx: click.Context,
    name: str,
    new_name: str,
    box: str | None,
) -> None:
    """
    Rename a net. Prevent duplicate net names (regardless of type).
    """
    resolved_box = _resolve_box(ctx, box)

    recs = _fetch_saved_nets(ctx, resolved_box)

    src = next((r for r in recs if r.get("name") == name), None)
    if not src:
        click.secho(f"Net '{name}' not found on {resolved_box}.", fg="yellow")
        ctx.exit(1)

    duplicate = next((r for r in recs if r.get("name") == new_name), None)
    if duplicate:
        click.secho(
            f"Cannot rename: a net named '{new_name}' already exists on box {resolved_box}.",
            fg="red",
        )
        ctx.exit(1)

    # PUT to the old name with the new name in the body = rename semantics.
    # live_path is a list-time annotation, not part of the stored record.
    record = {k: v for k, v in src.items() if k != "live_path"}
    record["name"] = new_name
    _save_net_http(ctx, resolved_box, record, old_name=name)
    click.secho(
        f"Renamed '{name}' → '{new_name}' on box {resolved_box}.", fg="green"
    )

def _net_address(record: dict) -> Optional[str]:
    for mapping in record.get("mappings") or []:
        if mapping.get("device_override"):
            return mapping["device_override"]
    return record.get("address")


@nets.command("set-capture",
              help="Pair a scope with the HDMI capture card its live view is taken from")
@click.argument("name")
@click.option("--port", "port_path", default=None,
              help="USB port of the capture card (as `lager instruments` lists it)")
@click.option("--device", default=None,
              help="A /dev/videoN node, for a card the box does not recognize")
@click.option("--screen", is_flag=True,
              help="Read the live view from the scope's own screenshot over USB instead "
                   "of a capture card (a few frames a second)")
@click.option("--clear", is_flag=True, help="Unpair the scope from its capture card")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def set_capture_cmd(ctx: click.Context, name: str, port_path: str | None,
                    device: str | None, screen: bool, clear: bool, box: str | None) -> None:
    """
    A Rigol MSO5000's live view is its HDMI output, captured by a USB HDMI
    capture card. Nothing on USB ties the card to the scope, so the pairing
    is said here, once, on any of the scope's nets; the box confirms it when
    the scope is next opened, by changing the scope's screen and watching the
    video change.
    """
    resolved_box = _resolve_box(ctx, box)
    if sum(bool(x) for x in (port_path, device, screen, clear)) > 1:
        click.secho("Give one of --port, --device, --screen or --clear.", fg="red", err=True)
        ctx.exit(1)

    recs = _fetch_saved_nets(ctx, resolved_box)
    target = next((r for r in recs if r.get("name") == name), None)
    if target is None or target.get("role") not in ("scope", "scope-channel"):
        click.secho(f"No scope net named '{name}' on {resolved_box}.", fg="red", err=True)
        ctx.exit(1)
    instrument = str(target.get("instrument") or "").lower()
    if "rigol" not in instrument and "mso5" not in instrument:
        click.secho(f"'{name}' is a {target.get('instrument')}, which streams without a "
                    "capture card.", fg="yellow", err=True)
        ctx.exit(1)

    capture = None
    if screen:
        capture = {"device": "screen"}
    elif device:
        capture = {"device": device}
    elif not clear:
        cards = [d for d in _fetch_instruments(ctx, resolved_box)
                 if "capture" in (d.get("net_type") or [])]
        if port_path:
            cards = [c for c in cards if c.get("port_path") == port_path]
        if len(cards) != 1:
            if not cards:
                click.secho("No HDMI capture card " + (f"on USB port {port_path} "
                            if port_path else "") + f"is attached to {resolved_box}.",
                            fg="red", err=True)
            else:
                click.secho("Several capture cards are attached; name one with --port:",
                            fg="yellow", err=True)
                for card in cards:
                    click.echo(f"  --port {card.get('port_path')}  {card.get('name')} "
                               f"({', '.join((card.get('channels') or {}).get('capture', []))})",
                               err=True)
            ctx.exit(1)
        card = cards[0]
        capture = {key: card.get(key) for key in ("vid", "pid", "serial", "port_path")
                   if card.get(key)}

    # One pairing per scope: the scope's other nets give theirs up, so no two
    # can disagree about which card is the scope's.
    address = _net_address(target)
    for rec in recs:
        same_scope = rec is target or (address and _net_address(rec) == address)
        if not same_scope or rec.get("role") not in ("scope", "scope-channel"):
            continue
        record = {k: v for k, v in rec.items() if k != "live_path"}
        if rec is target and capture:
            record["capture"] = capture
        elif "capture" in record:
            del record["capture"]
        else:
            continue
        _save_net_http(ctx, resolved_box, record)

    if screen:
        click.secho(f"'{name}' takes its live view from the scope's screenshot over USB.",
                    fg="green")
    elif capture:
        where = capture.get("port_path") and f"USB port {capture['port_path']}" \
            or capture.get("device")
        click.secho(f"'{name}' takes its live view from the capture card on {where}.",
                    fg="green")
    else:
        click.secho(f"'{name}' has no capture card; it works without a live view.",
                    fg="green")


# Instrument families whose gpio nets can declare a power-up level:
# (backend name the box reports, device label, instruments it matches).
# Mirrors the box's table (box/lager/io/gpio/power_up/__init__.py FAMILIES) so
# a bad request fails before anything is written; the box still decides, and
# a box older than a family here refuses that family itself.
_POWER_UP_FAMILIES = (
    ("labjack", "LabJack", re.compile(r"labjack[_\-\s]*(t7|u3)", re.IGNORECASE)),
    ("ftdi", "FTDI", re.compile(r"(ft232h|ft2232h|ft4232h|ftdi)", re.IGNORECASE)),
)
_POWER_UP_SUPPORTED = "LabJack T7 and U3 nets and FTDI nets on AD0-AD7"
_POWER_UP_LEVELS = ("low", "high", "none")


def _is_ftdi_acbus(pin) -> bool:
    """True for an FTDI ACBUS pin (AC0-AC7, or 8-15), which cannot hold a level."""
    text = str(pin if pin is not None else "").strip().upper()
    if text.startswith("AC"):
        return True
    try:
        return int(text) >= 8
    except ValueError:
        return False


# FTDI gpio nets drive ADBUS only. The box's GPIO driver uses pyftdi's
# GpioAsyncController, which is 8 bits wide, so an ACBUS net (AC0-AC7) used
# to save fine and then fail at its first read or write. The box refuses it
# too (box/lager/io/gpio/ft232h_gpio.py); checking here moves that refusal to
# save time, also against a box whose scanner still offers pins 8-15.
_FTDI_INSTRUMENT_RE = re.compile(r"(ft232h|ft2232h|ft4232h|ftdi)", re.IGNORECASE)


def _ftdi_gpio_acbus_problem(role, instrument, pin) -> Optional[str]:
    """Why a ``role`` net on ``pin`` of ``instrument`` cannot be saved, or None."""
    if role != "gpio" or not _FTDI_INSTRUMENT_RE.search(str(instrument or "")):
        return None
    if not _is_ftdi_acbus(pin):
        return None
    return (f"Pin '{pin}' is an FTDI ACBUS pin (AC0-AC7). Lager cannot drive "
            "ACBUS pins as gpio. Use an ADBUS pin (AD0-AD7).")


def _power_up_family(instrument) -> Optional[str]:
    """The power-up backend name for ``instrument``, or None."""
    text = str(instrument or "")
    for name, _label, pattern in _POWER_UP_FAMILIES:
        if pattern.search(text):
            return name
    return None


def _power_up_label(backend) -> str:
    """What the report calls a device of ``backend`` ("LabJack")."""
    for name, label, _pattern in _POWER_UP_FAMILIES:
        if name == backend:
            return label
    return "Device"


def _power_up_problem(record: dict) -> Optional[str]:
    """Why ``record`` cannot declare a power-up level, or None."""
    if record.get("role") != "gpio":
        return f"'{record.get('name')}' is a {record.get('role')} net; power-up levels are for gpio nets"
    family = _power_up_family(record.get("instrument"))
    if family is None:
        return (f"'{record.get('name')}' is on a {record.get('instrument') or 'unknown instrument'}, "
                f"which lager cannot set a power-up level on; only {_POWER_UP_SUPPORTED} can have one")
    if family == "ftdi" and _is_ftdi_acbus(record.get("pin")):
        return (f"'{record.get('name')}' is on an FTDI ACBUS pin; an FTDI power-up level "
                "can only be declared on AD0-AD7")
    return None


@nets.command("set-power-up", help="Declare the level gpio nets power up at")
@click.argument("items", nargs=-1, required=True, metavar="NET... LEVEL")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def set_power_up_cmd(ctx: click.Context, items: tuple, box: str | None) -> None:
    """
    LEVEL is low, high or none (clears the declaration). There is no default:
    LOW switches an active-high load off but asserts an active-low line such as
    a reset, and an input net must stay undeclared.

    This only records the level on the box. Run `lager nets apply-power-up` to
    apply it: a LabJack stores it in flash, and an FTDI part's level is kept on
    the box and driven once the part is back on USB after a power cycle.
    """
    if len(items) < 2:
        raise click.UsageError("Give one or more net names, then the level (low, high or none).")
    *names, level = items
    level = level.strip().lower()
    if level not in _POWER_UP_LEVELS:
        raise click.UsageError(f"LEVEL must be low, high or none, got '{items[-1]}'.")

    resolved_box = _resolve_box(ctx, box)
    recs = _fetch_saved_nets(ctx, resolved_box)
    by_name = {}
    for rec in recs:
        by_name.setdefault(rec.get("name"), rec)
    problems = []
    for name in names:
        rec = by_name.get(name)
        if rec is None:
            problems.append(f"no net named '{name}' on {resolved_box}")
        elif level != "none":
            problem = _power_up_problem(rec)
            if problem:
                problems.append(problem)
    if problems:
        for problem in problems:
            click.secho(f"Error: {problem}", fg="red", err=True)
        ctx.exit(1)

    value = None if level == "none" else level
    for name in names:
        _box_request(ctx, resolved_box, "PUT", f"/nets/{_quote(name, safe='')}/power-up",
                     json_body={"power_up": value})
        if value:
            click.secho(f"'{name}' powers up {value.upper()}.", fg="green")
        else:
            click.secho(f"'{name}' has no declared power-up level.", fg="green")
    click.echo(f"Apply it with: lager nets apply-power-up --box {box or resolved_box}")


@nets.command("set-console",
              help="Name the uart net that carries a debug net's DUT console")
@click.argument("debug_net", metavar="DEBUG_NET")
@click.argument("uart_net", metavar="UART_NET|none")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def set_console_cmd(ctx: click.Context, debug_net: str, uart_net: str, box: str | None) -> None:
    """
    `lager debug DEBUG_NET flash|reset --wait-boot REGEX` then watches
    UART_NET's console (`lager console`) when no --console is given. `none`
    clears it.
    """
    resolved_box = _resolve_box(ctx, box)
    value = None if uart_net.strip().lower() == "none" else uart_net.strip()
    recs = _fetch_saved_nets(ctx, resolved_box)
    problems = []
    if not any(r.get("name") == debug_net and r.get("role") == "debug" for r in recs):
        problems.append(f"no debug net named '{debug_net}' on {resolved_box}")
    if value and not any(r.get("name") == value and r.get("role") == "uart" for r in recs):
        problems.append(f"no uart net named '{value}' on {resolved_box}")
    if problems:
        for problem in problems:
            click.secho(f"Error: {problem}", fg="red", err=True)
        ctx.exit(1)

    _box_request(ctx, resolved_box, "PUT", f"/nets/{_quote(debug_net, safe='')}/console",
                 json_body={"console_net": value})
    if value:
        click.secho(f"'{debug_net}' --wait-boot watches the console of '{value}'.", fg="green")
    else:
        click.secho(f"'{debug_net}' has no saved console net.", fg="green")


_SAFE_STATES = ("off", "low", "high", "zero", "none")


@nets.command("set-safe-state",
              help="Declare what nets are put back to after every lager python job")
@click.argument("items", nargs=-1, required=True, metavar="NET... STATE")
@click.option("--role", default=None,
              help="Only the records of this role, when one name is saved under several.")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def set_safe_state_cmd(ctx: click.Context, items: tuple, role: str | None,
                       box: str | None) -> None:
    """
    STATE is one of:

    \b
      off   power-supply, battery, solar or eload: output/input disabled
      low   gpio: driven low
      high  gpio: driven high
      zero  dac: 0 V
      none  clear the declaration; the net is never touched

    After every `lager python` job -- however it ended: normal exit, error,
    --timeout, --kill, or a client that went away -- the box puts each net
    that declares a safe state back into it, before the next job may start.
    `lager bench safe` does the same on demand. Nets that declare none are
    never touched, and USB hub ports cannot have a safe state.

    The box checks each value against the net's role and refuses one that
    does not fit.
    """
    if len(items) < 2:
        raise click.UsageError("Give one or more net names, then the state "
                               f"({', '.join(_SAFE_STATES)}).")
    *names, state = items
    state = state.strip().lower()
    if state not in _SAFE_STATES:
        raise click.UsageError(
            f"STATE must be one of {', '.join(_SAFE_STATES)}, got '{items[-1]}'.")

    resolved_box = _resolve_box(ctx, box)
    value = None if state == "none" else state
    body = {"safe_state": value}
    if role:
        body["role"] = role
    for name in names:
        _box_request(ctx, resolved_box, "PUT", f"/nets/{_quote(name, safe='')}/safe-state",
                     json_body=body)
        if value:
            click.secho(f"'{name}' is put back to {value} after every job.", fg="green")
        else:
            click.secho(f"'{name}' has no safe state; it is never touched.", fg="green")


def _power_up_backstops_ok(report: dict) -> bool:
    """False if a host-stored device reports that nothing will drive its levels.

    A box predating the backstop omits the key, which is not read as a failure.
    """
    return not any(d.get("storage") == "host" and d.get("backstop") is False
                   for d in report.get("devices", []))


def _render_power_up_report(report: dict) -> None:
    for dev in report.get("devices", []):
        model = dev.get("model")
        serial = dev.get("serial")
        # An error entry carries only its device_id, so name the device by that.
        # A box predating backend names reported LabJacks only.
        title = _power_up_label(dev.get("backend") or "labjack") + (f" {model}" if model else "")
        if serial:
            title += f" (serial {serial})"
        elif dev.get("device_id"):
            title += f" ({dev['device_id']})"
        click.secho(title, bold=True)
        if dev.get("error"):
            click.secho(f"  Error: {dev['error']}", fg="red")
            continue
        if dev.get("factory"):
            click.echo("  Stored boot config: factory (every pin powers up as a pulled-up input)")
        elif dev.get("stored_known") is False:
            click.echo("  Stored boot config: custom, not saved by lager (stored levels unknown)")
        rows = [["NET", "PIN", "DECLARED", "STORED", "STATUS"]]
        for pin in dev.get("pins", []):
            ok = pin.get("stored") == pin.get("declared")
            rows.append([pin.get("net") or "", pin.get("dio_name") or "",
                         (pin.get("declared") or "").upper(),
                         (pin.get("stored") or "").upper(),
                         "OK" if ok else "CHANGE"])
        widths = [max(len(r[i]) for r in rows) for i in range(5)]
        for row in rows:
            click.echo("  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
        host = dev.get("storage") == "host"
        if host:
            click.echo("  Kept on the box: the part stores nothing, so the box drives these "
                       "levels once the part is back on USB after a power cycle.")
            if dev.get("backstop") is False:
                click.secho("  The box's power-up watch is off: the levels are "
                            "driven only when lager next opens the channel.", fg="yellow")
            if dev.get("held") is False:
                click.secho("  Power-cycled and not opened since: its pins are pulled-up "
                            "inputs (HIGH) right now.", fg="yellow")
        if dev.get("stale"):
            click.secho("  Recorded for pins no net declares (apply removes them): "
                        + ", ".join(dev["stale"]), fg="yellow")
        if dev.get("undeclared_outputs"):
            click.secho("  Outputs no net declares (frozen as-is by a T7 save): "
                        + ", ".join(dev["undeclared_outputs"]), fg="yellow")
        if dev.get("written"):
            click.secho("  Saved on the box." if host else "  Written to flash.", fg="green")
        elif dev.get("in_sync"):
            click.echo("  Stored config matches; nothing to write.")
    if report.get("undeclared"):
        click.secho("gpio nets with no declared power-up level (they power up as "
                    "pulled-up inputs): " + ", ".join(report["undeclared"]), fg="yellow")


@nets.command("apply-power-up",
              help="Apply each device's power-up levels from its gpio nets")
@click.option("--box", help="Lager Box name or IP")
@click.option("--dry-run", is_flag=True, help="Show the changes and write nothing")
@click.option("--check", is_flag=True,
              help="Read only; exit 1 if any device's stored levels differ from its nets")
@click.option("--yes", is_flag=True, help="Do not ask before driving pins and storing levels")
@click.option("--allow-undeclared", is_flag=True,
              help="On a T7, save outputs that no net declares at their current level")
@click.option("--json", "as_json", is_flag=True, help="Print the report as JSON")
@click.pass_context
def apply_power_up_cmd(ctx: click.Context, box: str | None, dry_run: bool, check: bool,
                       yes: bool, allow_undeclared: bool, as_json: bool) -> None:
    """
    Each gpio net on a LabJack T7 or U3, or on an FTDI AD0-AD7 pin, can declare
    a power-up level with `lager nets set-power-up`. This command groups the
    declared nets by device, compares them with what is stored, and updates any
    device that differs. It drives the declared pins now, and stores levels
    only when something changed.

    A LabJack stores the levels in flash and applies them as it boots. An FTDI
    part stores nothing: the box keeps the levels, and its hardware service
    drives them once the part is back on USB after a power cycle. Until then
    the pins read HIGH, so fit a pull-down to any line that switches a load.
    --check also fails when that hardware service is not watching for the part.

    A T7 saves its whole current I/O configuration (every pin, the DAC outputs,
    the analog input settings), so it refuses while an undeclared pin is an
    output unless --allow-undeclared is given.

    --check is safe to run in CI or a nightly job: it only reads.
    """
    if dry_run and check:
        raise click.UsageError("Give --dry-run or --check, not both.")
    resolved_box = _resolve_box(ctx, box)
    plan = _box_request(ctx, resolved_box, "POST", "/nets/power-up",
                        json_body={"mode": "plan"})
    errors = any(d.get("error") for d in plan.get("devices", []))

    if check or dry_run or plan.get("in_sync"):
        if as_json:
            click.echo(json.dumps(plan, indent=2))
        else:
            _render_power_up_report(plan)
            if not plan.get("devices"):
                click.echo("No gpio net declares a power-up level.")
            elif plan.get("in_sync") and not check and not dry_run:
                click.secho("Every device already matches its nets; nothing written.",
                            fg="green")
        if check and not (plan.get("in_sync") and _power_up_backstops_ok(plan)):
            ctx.exit(1)
        if errors:
            ctx.exit(1)
        return

    pending = [d for d in plan.get("devices", []) if not d.get("in_sync") and not d.get("error")]
    if not as_json:
        _render_power_up_report(plan)
    if not yes:
        pins = sum(len(d.get("pins", [])) for d in pending)
        from ...output import confirm
        confirm(f"Drive {pins} declared pin(s) now and store the power-up levels of "
                f"{len(pending)} device(s)?", declined_message="Aborted.")

    result = _box_request(ctx, resolved_box, "POST", "/nets/power-up",
                          json_body={"mode": "apply", "allow_undeclared": allow_undeclared})
    if as_json:
        click.echo(json.dumps(result, indent=2))
    else:
        click.echo()
        _render_power_up_report(result)
    if any(d.get("error") for d in result.get("devices", [])):
        ctx.exit(1)


@nets.command("add")
@click.argument("name")
@click.argument("role")
@click.argument("channel")
@click.argument("address")
@click.option("--box", help="Lager Box name or IP")
@click.option("--jlink-script", type=click.Path(exists=True),
              help="J-Link script file for debug nets (stored on box)")
@click.option("--openocd-config", type=click.Path(exists=True),
              help="OpenOCD .cfg/.tcl file for debug nets (stored on box). "
                   "Replaces the auto-detected interface cfg.")
@click.option("--sda", default=None,
              help="LabJack SDA pin for i2c nets (e.g. FIO4, EIO0, or DIO number)")
@click.option("--scl", default=None,
              help="LabJack SCL pin for i2c nets (e.g. FIO5, EIO1, or DIO number)")
@click.option("--cs", default=None,
              help="LabJack chip-select pin for spi nets; omit for 3-pin SPI "
                   "with manual chip select")
@click.option("--sck", default=None,
              help="LabJack clock pin for spi nets (e.g. FIO1, EIO2, or DIO number)")
@click.option("--mosi", default=None,
              help="LabJack MOSI pin for spi nets (e.g. FIO2, EIO3, or DIO number)")
@click.option("--miso", default=None,
              help="LabJack MISO pin for spi nets (e.g. FIO3, EIO4, or DIO number)")
@click.option("--interface", default=None, metavar="[A|B|C|D]",
              type=click.Choice(["A", "B", "C", "D"], case_sensitive=False),
              help="FTDI channel for a gpio, i2c or spi net on an FT2232H or "
                   "FT4232H. The default is A.")
@click.option("--power-up", "power_up", default=None,
              type=click.Choice(["low", "high"], case_sensitive=False),
              help="Level a gpio net powers up at (LabJack T7/U3, or FTDI AD0-AD7). "
                   "Apply it afterwards with `lager nets apply-power-up`.")
@click.pass_context
def add_cmd(ctx, name, role, channel, address, box, jlink_script, openocd_config,
            sda, scl, cs, sck, mosi, miso, interface, power_up):
    """
    Add a net using inferred instrument from VISA address.

    For LabJack i2c/spi nets, custom pins may be chosen with --sda/--scl
    (i2c) or --cs/--sck/--mosi/--miso (spi). A T7 accepts any DIO pin
    (FIO0-FIO7, EIO0-EIO7, CIO0-CIO3, MIO0-MIO2); a U3 has no MIO block and
    stops at CIO3, and its FIO0-FIO3 are fixed analog inputs that cannot carry
    a digital net at all. When pin options are given, the CHANNEL argument is
    ignored (pass e.g. 'custom').

    \b
    Examples:
      lager nets add mybus i2c FIO4-FIO5 <addr>
      lager nets add mybus i2c custom <addr> --sda EIO0 --scl EIO1
      lager nets add flash spi custom <addr> --cs FIO6 --sck FIO7 --mosi EIO0 --miso EIO1
      lager nets add ctrl gpio 5 <ft4232h-addr> --interface C
    """
    from ...box_storage import resolve_and_validate_box

    # Normalize legacy role tokens ("supply" -> "power-supply") before any
    # validation or save: the saved role string must be the canonical one or
    # the instrument CLIs / box dispatcher refuse to drive the net.
    role = _canonical_role(role)

    # A debug net carries one of jlink_script / openocd_config, never both
    # (``set-script`` keeps the same rule). Checked before any box call.
    if jlink_script and openocd_config:
        raise click.UsageError(
            "Give --jlink-script or --openocd-config, not both: a debug net "
            "holds one of them. The J-Link script is for a J-Link probe, the "
            "OpenOCD config for an OpenOCD probe."
        )

    # Resolve and validate the box name
    resolved_box = resolve_and_validate_box(ctx, box)

    # ─────────── load devices and nets ──────────
    devs       = _fetch_instruments(ctx, resolved_box)
    saved_nets = _fetch_saved_nets(ctx, resolved_box)

    # ─────────── resolve instrument ─────────────
    # For UART nets, allow a direct device path (e.g., /dev/ttyUSB0) when a USB serial is unavailable.
    is_uart_device_path = (
        role == "uart" and isinstance(channel, str) and channel.startswith("/dev/")
    )

    instrument = next(
        (d.get("name", "Unknown") for d in devs if d.get("address") == address),
        None,
    )
    if instrument is None:
        if not is_uart_device_path:
            click.secho(f"Error: No instrument found for address {address}", fg="red", err=True)
            ctx.exit(1)
        instrument = "Unknown_UART_Device"

    # ─────────── address must be unambiguous ────
    if not is_uart_device_path:
        # The user already named a specific address. Refuse only when that
        # address cannot identify one device -- i.e. two present devices
        # report it. A second Acroname carries its own serial and is fine;
        # a second LabJack T7 is not, because its address has no serial in it.
        if address in ambiguous_addresses(devs):
            click.secho(
                f"Error: {describe_ambiguity(instrument, address)}",
                fg="red", err=True,
            )
            ctx.exit(1)

        # ─────────── tuple must exist ───────────────
        dev_match = next((d for d in devs if d.get("address") == address), None)
        if not dev_match:
            click.secho(
                f"No instrument with address {address} is present on {resolved_box}.",
                fg="red",
            )
            ctx.exit(1)

        chan_map = dev_match.get("channels") or {}
        role_chans = chan_map.get(role)
        if role == "uart" and dev_match.get("tty_paths"):
            # Validate against the per-device tty list, not the shared
            # channel map an older box may have cross-wired between
            # identical adapters (issue #213).
            role_chans = uart_channel_paths(dev_match, role_chans)
    else:
        chan_map = {}
        role_chans = None

    # ─────────── custom LabJack i2c/spi pins ──────────
    # Validates the pin options against role/instrument and converts them to
    # the params dict the box dispatchers consume. When set, the CHANNEL
    # argument is replaced by the labeled pin summary and channel validation
    # against the scanner's default pin string is skipped.
    custom_pins = _build_custom_pin_config(
        role, instrument,
        {"sda": sda, "scl": scl, "cs": cs, "sck": sck, "mosi": mosi, "miso": miso},
    )
    if custom_pins is not None:
        channel = custom_pins["pin"]
        role_chans = None
        claimed = _labjack_claimed_pins(saved_nets, address)
        for pin_name in custom_pins["pin"].split(" "):
            _, _, pname = pin_name.partition(":")
            if pname in claimed:
                other_name, other_role = claimed[pname]
                click.secho(
                    f"Warning: pin {pname} is already used by net "
                    f"'{other_name}' ({other_role}).",
                    fg="yellow", err=True,
                )

    # ─────────── FTDI ACBUS gpio ───────────
    acbus_problem = _ftdi_gpio_acbus_problem(role, instrument, channel)
    if acbus_problem:
        raise LagerError(acbus_problem)

    # ─────────── FTDI channel (--interface) ───────────
    ftdi_params = _ftdi_interface_params(role, instrument, interface)
    new_interface = _normalize_ftdi_interface((ftdi_params or {}).get("interface"))

    if role == "debug":
        # One debug net per channel, the rule add-all and the TUI already
        # apply: a multi-channel FTDI names its channel as a device suffix
        # (STM32F4x@B), and a probe with no suffix keeps one net per address.
        new_suffix = _debug_channel_suffix(channel)
        for net in saved_nets:
            if (
                net["role"] == "debug"
                and net["instrument"] == instrument
                and net["address"] == address
                and _debug_channel_suffix(net.get("pin") or net.get("channel")) == new_suffix
            ):
                click.secho(
                    f"A debug net already exists for instrument {instrument} at {address}.",
                    fg="red",
                )
                ctx.exit(1)
    else:
        # UART device-path mode skips channel validation because the tty path is supplied directly.
        if is_uart_device_path:
            role_chans = None
        # Normal validation for channel availability on the device
        # Declared channel-less: the net is the instrument, so whatever was
        # passed for a channel is dropped rather than saved. A pin here is
        # what the box reads to tell a scope from one of its channels.
        if role_chans == []:
            channel = CHANNEL_LESS

        if role_chans == "NA":
            click.secho(
                f"The role '{role}' is not available for the instrument at {address}.",
                fg="red",
            )
            ctx.exit(1)

        if role_chans:
            if isinstance(role_chans, str):
                role_chans = [s.strip() for s in role_chans.split(",")]
            elif not isinstance(role_chans, list):
                role_chans = [role_chans]

            if str(channel) not in [str(ch) for ch in role_chans]:
                click.secho(
                    f"The channel '{channel}' is not valid for role '{role}' on the instrument at {address}.",
                    fg="red",
                )
                # Naming what IS valid, the way the role rejection below
                # does. Both lines stay on stdout with the one above them:
                # cli/setup.py pins only click>=8.1.2, and 8.2's CliRunner
                # stopped folding stderr into result.output, so moving them
                # would change what every existing CLI test can see.
                click.secho(
                    f"Valid {role} channels for {instrument}: "
                    f"{', '.join(str(ch) for ch in role_chans)}"
                )
                hint = _channel_rejection_hint(instrument, role, channel)
                if hint:
                    click.secho(hint, fg="yellow")
                ctx.exit(1)

    # ─────────── unique net name (regardless of type) ────────────────
    if any(n["name"] == name for n in saved_nets):
        click.secho(
            f"A net named '{name}' already exists. Net names must be globally unique.",
            fg="red",
        )
        ctx.exit(1)

    # ─────────── unique role/instrument/channel/address ──────────────
    # Saved roles are canonicalized for the comparison so legacy nets stored
    # with the short tokens ("supply") still block duplicates.
    # The FTDI channel is part of the identity: pin 4 on channel A and pin 4 on
    # channel B are different pins. A net with no interface compares as A, so
    # nothing changes for any other instrument.
    if any(
        _canonical_role(n.get("role", "")) == role
        and n["instrument"] == instrument
        and str(n["pin"]) == str(channel)
        and n["address"] == address
        and _normalize_ftdi_interface((n.get("params") or {}).get("interface")) == new_interface
        for n in saved_nets
    ):
        click.secho(
            "A net with the same role / instrument / channel / address already exists.",
            fg="red",
        )
        ctx.exit(1)

    # ─────────── single-channel dual-role notice ─────────────────────
    # A saved net on one of these chips no longer blocks the second role:
    # the drivers re-assert their own entry mode on every write, so a
    # deliberate two-role setup works. Warn once and proceed.
    if instrument in _SINGLE_CHANNEL_INST:
        taken_roles = sorted({
            _canonical_role(n.get("role", ""))
            for n in saved_nets
            if canonical_instrument(n["instrument"]) == instrument and n["address"] == address
        })
        if taken_roles:
            click.secho(
                dual_role_notice(instrument, address, "/".join(taken_roles)),
                fg="yellow", err=True,
            )

    if role not in INSTRUMENT_NET_MAP.get(canonical_instrument(instrument), []) and not is_uart_device_path:
        supported_types = INSTRUMENT_NET_MAP.get(canonical_instrument(instrument), [])
        click.secho(
            f"Error: Instrument '{instrument}' does not support net type '{role}'",
            fg="red",
            err=True,
        )
        if supported_types:
            click.secho(f"Supported net types for {instrument}: {', '.join(supported_types)}", err=True)
        else:
            click.secho(f"No net types are defined for instrument '{instrument}'", fg="yellow", err=True)
        ctx.exit(1)

    # ─────────── persist new net ─────────────────────────────────────
    net_data = {
        "name":       name,
        "role":       role,
        "address":    address,
        "instrument": instrument,
        "pin":        channel,
    }
    net_params: dict = {}
    if custom_pins is not None:
        net_params.update(custom_pins["params"])
    if ftdi_params:
        net_params.update(ftdi_params)
    if net_params:
        net_data["params"] = net_params
    if is_uart_device_path:
        net_data["device_path"] = channel
    if power_up:
        problem = _power_up_problem(net_data)
        if problem:
            click.secho(f"Error: --power-up: {problem}", fg="red", err=True)
            ctx.exit(1)
        net_data["power_up"] = power_up.lower()

    # Handle J-Link script / OpenOCD config for debug nets. The file must be
    # the script itself: saved_nets.json stores it base64-encoded, and a copy
    # of that field passed here used to be encoded again and silently dropped
    # by J-Link. Both flags together are refused at the top of the command.
    for flag, path, field in (("--jlink-script", jlink_script, "jlink_script"),
                              ("--openocd-config", openocd_config, "openocd_config")):
        if not path:
            continue
        if role != "debug":
            click.secho(f"Warning: {flag} is only applicable for debug nets, ignoring.",
                        fg='yellow', err=True)
            continue
        import base64
        try:
            display_name, raw_bytes = _read_debug_script_input(path)
        except click.ClickException as e:
            click.secho(f"Error: {e.message}", fg='red', err=True)
            ctx.exit(1)
        if _looks_like_encoded_script(raw_bytes):
            click.secho(
                f"Error: {display_name} looks base64-encoded, as the {field} field of "
                "saved_nets.json stores it. Pass the script itself; decode it first, "
                f"e.g. `base64 -d {display_name} > decoded{_SCRIPT_SUFFIX[field]}`.",
                fg='red', err=True)
            ctx.exit(1)
        net_data[field] = base64.b64encode(raw_bytes).decode('ascii')

    _save_net_http(ctx, resolved_box, net_data)

    click.secho(f"Saved new net '{name}' on {resolved_box}.", fg="green")


def _print_assign_listing(data: dict) -> None:
    """Render the three sections of ``lager nets assign --list``."""
    click.secho("Assignable devices:", bold=True)
    for entry in data.get("catalog") or []:
        roles = ", ".join(entry.get("roles") or [])
        baud = entry.get("default_baud")
        baud_note = f", default baud {baud}" if baud else ""
        click.echo(f"  {entry['name']} — {entry.get('display_name', entry['name'])}"
                   f" ({roles}{baud_note})")

    click.echo()
    click.secho("Assignments:", bold=True)
    assignments = data.get("assignments") or []
    if not assignments:
        click.echo("  (none)")
    for a in assignments:
        ident = (f"serial {a['serial']}" if a.get("serial")
                 else f"port {a.get('port_path')}")
        baud_note = f"  baud {a['baud']}" if a.get("baud") else ""
        status = f"→ {a['tty']}" if a.get("tty") else "(cable not connected)"
        click.echo(f"  {a.get('instrument')}  cable {ident}"
                   f"  [{a.get('vid')}:{a.get('pid')}]{baud_note}  {status}")

    click.echo()
    click.secho("Unassigned USB-serial cables:", bold=True)
    cables = data.get("cables") or []
    if not cables:
        click.echo("  (none)")
    for c in cables:
        serial_note = f"serial {c['serial']}" if c.get("serial") else "no serial"
        product = f"  {c['product']}" if c.get("product") else ""
        click.echo(f"  {serial_note}  port {c.get('port_path')}"
                   f"  [{c.get('vid')}:{c.get('pid')}]  {c.get('tty')}{product}")
        # Older boxes omit the durable names; a serial-less cable's by-id
        # name can be shared with a twin, so by-path is shown for it instead.
        durable = (c.get("by_id") if c.get("serial") else None) or c.get("by_path")
        if durable:
            click.echo(f"      {durable}")


@nets.command("assign")
@click.argument("device", required=False)
@click.option("--list", "list_", is_flag=True,
              help="List assignable devices, current assignments, and unassigned cables")
@click.option("--serial", "usb_serial",
              help="USB serial number of the cable (durable; survives port moves)")
@click.option("--port", "port_path",
              help="USB port path (sysfs name, e.g. 1-1.2); pins the assignment to a "
                   "physical box port — for cables without a usable serial number")
@click.option("--baud", type=int,
              help="Baud-rate override; must match the instrument's front-panel setting")
@click.option("--remove", "remove_", is_flag=True,
              help="Remove the assignment matching --serial/--port")
# Optional-value option: bare `--as-net` derives the net name from the device.
# NOTE: no explicit `default=` — click only allows omitting the value while the
# default is unset (`_flag_needs_value`); the parameter still resolves to None
# when the option is absent.
@click.option("--as-net", "as_net", is_flag=False, flag_value="",
              help="Also create a net for the instrument (optionally pass a net name; "
                   "defaults to the device name)")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def assign_cmd(ctx, device, list_, usb_serial, port_path, baud, remove_, as_net, box):
    """Assign a USB-serial cable to a known instrument (e.g. a Rigol DP711).

    Some instruments are RS-232-only: the box sees their USB-serial cable, not
    the instrument behind it. Assigning the cable tells the box what is on the
    other end. The assignment is stored on the box, survives reboots and
    replugs, and makes the instrument show up in `lager instruments`,
    `lager nets add`, and the TUI. Assign once per cable; create nets as usual
    afterwards.

    \b
    Examples:
      lager nets assign --list
      lager nets assign Rigol_DP711 --serial 00000006
      lager nets assign Rigol_DP711 --port 1-1.2 --baud 19200 --as-net main_supply
      lager nets assign --remove --serial 00000006
    """
    from ...box_storage import resolve_and_validate_box

    resolved_box = resolve_and_validate_box(ctx, box)

    if sum(map(bool, (list_, remove_, device))) != 1:
        raise LagerError(
            "Choose one of: --list, DEVICE --serial/--port, or --remove --serial/--port.",
            fixes=[
                "See devices and cables: lager nets assign --list",
                "Assign: lager nets assign Rigol_DP711 --serial <USB_SERIAL>",
                "Unassign: lager nets assign --remove --serial <USB_SERIAL>",
            ],
        )

    def _require_cable_identity():
        if bool(usb_serial) == bool(port_path):
            raise LagerError(
                "Identify the cable with exactly one of --serial or --port.",
                fixes=["Find both in: lager nets assign --list"],
            )

    def _run_backend(method: str, path: str, json_body=None) -> dict:
        """One /custom-devices/* round-trip; box 400s become LagerErrors."""
        import requests
        from ...gateway_auth import auth_headers_for_box
        from ...box_storage import _check_gateway

        url = f"http://{resolved_box}:{NET_HTTP_PORT}{path}"
        try:
            resp = requests.request(method, url, json=json_body,
                                    headers=auth_headers_for_box(resolved_box),
                                    timeout=_NETS_HTTP_TIMEOUT)
            resp = _check_gateway(resp, resolved_box)
        except requests.RequestException as e:
            raise LagerError(
                "The box did not complete the assign command.",
                cause=str(e),
                fixes=[
                    "Check network/Tailscale and that the box is online.",
                    f"Make sure the box software is current: lager update {resolved_box}",
                ],
            )
        try:
            result = resp.json()
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise LagerError(
                "Unexpected response from the box.",
                cause=f"The assign backend did not return valid JSON (HTTP {resp.status_code}).",
                fixes=[f"Make sure the box software is current: lager update {resolved_box}"],
            )
        if not resp.ok:
            raise LagerError(
                "The box did not complete the assign command.",
                cause=result.get("error"),
                fixes=[
                    "See live cables and devices: lager nets assign --list",
                    f"Make sure the box software is current: lager update {resolved_box}",
                ],
            )
        return result

    # ─────────── --list ───────────
    if list_:
        _print_assign_listing(_run_backend("GET", "/custom-devices/list"))
        return

    # ─────────── --remove ───────────
    if remove_:
        _require_cable_identity()
        if baud is not None or as_net is not None:
            raise LagerError("--baud and --as-net cannot be combined with --remove.")
        payload = {"serial": usb_serial, "port_path": port_path}
        result = _run_backend("POST", "/custom-devices/remove", payload)
        if result.get("removed"):
            inst = result.get("instrument") or "device"
            click.secho(f"Removed the {inst} assignment.", fg="green")
            deleted = result.get("deleted_nets") or []
            if deleted:
                # Nets live and die with their assignment — the backend
                # cascades the delete; surface what went with it.
                click.secho(
                    f"Deleted {len(deleted)} net{'s' if len(deleted) != 1 else ''} "
                    f"bound to it: {', '.join(deleted)}.",
                    fg="yellow",
                )
            click.echo("The cable will be offered as a generic UART adapter again.")
        else:
            click.secho("No matching assignment found.", fg="yellow")
            click.echo("See current assignments: lager nets assign --list")
        return

    # ─────────── assign ───────────
    _require_cable_identity()
    payload = {"instrument": device, "serial": usb_serial, "port_path": port_path}
    if baud is not None:
        payload["baud"] = baud
    result = _run_backend("POST", "/custom-devices/assign", payload)

    inst = result.get("instrument", device)
    address = result.get("address", "")
    ident = f"serial {usb_serial}" if usb_serial else f"port {port_path}"
    click.secho(
        f"Assigned {inst} to the cable at {ident} "
        f"[{result.get('vid')}:{result.get('pid')}].",
        fg="green",
    )
    replaced = result.get("deleted_nets") or []
    if replaced:
        click.secho(
            f"Replaced the cable's previous assignment; deleted "
            f"{len(replaced)} stale net{'s' if len(replaced) != 1 else ''}: "
            f"{', '.join(replaced)}.",
            fg="yellow",
        )
    if result.get("baud"):
        click.echo(f"Baud override: {result['baud']}")
    click.echo(f"Address: {address}")

    # Net role/channel from the catalog facts the backend returned. The saved
    # net must carry the scanner/catalog role verbatim ("power-supply"): the
    # supply CLI (validate_net_exists) and the box dispatcher (ensure_role)
    # match the saved role string exactly. The short tokens nets-add
    # historically accepted ("supply") save a net those paths reject.
    roles = result.get("roles") or []
    net_role = roles[0] if roles else "power-supply"
    declared = (result.get("channels") or {}).get(net_role)
    # `or ["1"]` for a role the catalog does not describe at all, which is not
    # the same as one it describes as having no channels.
    channels = expand_channels(declared) if declared is not None else ["1"]
    channel = str(channels[0])

    if as_net is not None:
        net_name = as_net or inst.lower()
        click.echo()
        ctx.invoke(add_cmd, name=net_name, role=net_role, channel=channel,
                   address=address, box=resolved_box,
                   jlink_script=None, openocd_config=None)
    else:
        click.echo()
        click.echo("Create a net for it with:")
        click.echo(f"  lager nets add <name> {net_role} {channel} '{address}'")


# Name prefixes for roles whose first hyphenated word is not the prefix. A
# `scope` net stands for the whole instrument and would otherwise share the
# `scope` prefix with its `scope-channel` nets; the channels keep `scope<N>`.
# A `ble-sniffer` net would otherwise take `ble`, which reads as a BLE device.
_NET_NAME_PREFIX = {
    "power-supply": "supply",
    "scope": "oscilloscope",
    "ble-sniffer": "sniffer",
}


def _net_name_prefix(role: str) -> str:
    """The prefix `nets add-all` puts before the index in a role's net names."""
    return _NET_NAME_PREFIX.get(role, role.split("-")[0])


def _next_free_net_name(prefix: str, taken: set[str]) -> str:
    """`prefix` plus the lowest index from 1 up whose name is not in `taken`.

    Indices are free per name, not per role, so two roles that share a prefix
    can never produce the same name.
    """
    idx = 1
    while f"{prefix}{idx}" in taken:
        idx += 1
    return f"{prefix}{idx}"


@nets.command("add-all", help="Add all possible nets that can be created on the box")
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def create_all_cmd(ctx: click.Context, box: str | None, yes: bool) -> None:
    """
    Create all possible nets that can be created on a box.
    This command replicates the functionality of the 'Add Nets' page in the TUI.
    """
    resolved_box = _resolve_box(ctx, box)

    # Get available instruments and existing nets
    inst_list = _fetch_instruments(ctx, resolved_box)
    saved_nets = _fetch_saved_nets(ctx, resolved_box)

    if not inst_list:
        click.secho("No instruments found on the box.", fg="yellow")
        return

    # Generate all possible nets from instruments (without names yet)
    all_possible_nets: list[dict] = []

    for dev in inst_list:
        instr = dev.get("name", "Unknown")
        addr = dev.get("address", "NA")
        channel_map = dev.get("channels", {})

        for role, channels in (channel_map or {}).items():
            if role == "uart":
                # An empty list here means no tty was found, not a net without
                # a channel, so it must stay empty and offer nothing.
                channels = uart_channel_paths(dev, channels)
            else:
                channels = expand_channels(channels)
            for ch in channels:
                # A box whose scanner still offers FTDI ACBUS gpio pins.
                if _ftdi_gpio_acbus_problem(role, instr, ch):
                    continue
                # Special handling for UART devices:
                # For UART, the 'channels' list contains USB serial numbers
                # We store: instrument=device_name, chan=port, pin=usb_serial
                if role == "uart":
                    net_data = {
                        "instrument": instr,   # Device name (e.g., "Prolific_USB_Serial")
                        "chan": "0",          # Default port number
                        "pin": ch,            # USB serial number (e.g., "ABCD12345")
                        "type": role,
                        "net": None,  # Will assign name after filtering
                        "addr": addr,
                        "saved": False,
                    }
                else:
                    net_data = {
                        "instrument": instr,
                        "chan": ch,
                        "type": role,
                        "net": None,  # Will assign name after filtering
                        "addr": addr,
                        "saved": False,
                    }
                all_possible_nets.append(net_data)

    # Apply filtering logic similar to TUI's _get_addable_nets
    warnings = []

    # Addresses that more than one present device reports. Nets against these
    # are refused because the address cannot say which device it means. This
    # replaces a model-name check that skipped the whole family whenever two
    # of a model were present -- including families whose addresses are
    # perfectly distinct, and including LabJack, whose nets carry the bench's
    # AC relay control.
    #
    # chan_seen is keyed per DEVICE and ROLE, not per model. Keyed per model,
    # device B's channel "0" collided with device A's and marked the family
    # duplicate. Keyed without the role, two roles that legitimately share
    # one physical channel (a Keithley 2281S offers channel "1" as battery
    # AND as power-supply; an FT232H offers channel "0" per MPSSE role)
    # marked the device duplicate and silently skipped it.
    ambiguous: set[str] = ambiguous_addresses(inst_list)
    chan_seen: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    duplicate_hubs: set[str] = set()
    for net in all_possible_nets:
        # Ambiguous addresses are handled below, with a message that explains
        # the cause. Two devices sharing an address necessarily share a
        # device_key too, so letting them fall through here would re-report
        # the same condition as a channel clash.
        if net["addr"] in ambiguous:
            continue
        device_key = (net["instrument"], net["addr"])
        if (net["type"], net["chan"]) in chan_seen[device_key]:
            # The same channel offered twice for one role of ONE
            # uniquely-addressed device is a real duplicate from the scanner.
            duplicate_hubs.add(net["instrument"])
        chan_seen[device_key].add((net["type"], net["chan"]))

    # Mode-exclusive chips (FT232H): if a chip+addr has no saved net yet AND
    # the scanner produced candidates for more than one role, ``add-all``
    # can't pick for the user — refuse the whole chip and tell them to use
    # ``lager nets add`` or the TUI to choose a single role explicitly.
    mode_excl_roles: dict[tuple[str, str], set[str]] = defaultdict(set)
    for net in all_possible_nets:
        if canonical_instrument(net["instrument"]) in _MODE_EXCLUSIVE_INST:
            mode_excl_roles[(net["instrument"], net["addr"])].add(net["type"])
    ambiguous_mode_excl: set[tuple[str, str]] = set()
    for key, roles in mode_excl_roles.items():
        instrument, addr = key
        if len(roles) > 1 and not any(
            s.get("instrument") == instrument and s.get("address") == addr
            for s in saved_nets
        ):
            ambiguous_mode_excl.add(key)
            roles_str = ", ".join(sorted(roles))
            warnings.append(
                f"{instrument} at {addr} supports multiple modes ({roles_str}); "
                f"run `lager nets add` (or the TUI) to pick one — "
                f"this chip only runs one mode at a time."
            )

    # Single-channel dual-role chips get the same treatment while FRESH:
    # with no saved net and candidates for more than one role, ``add-all``
    # would double-book the chip's one output, and it can't pick a role for
    # the user. (Once one role is saved, the remaining role is added with
    # the dual-role notice — see below.)
    dual_role_candidates: dict[tuple[str, str], set[str]] = defaultdict(set)
    for net in all_possible_nets:
        if canonical_instrument(net["instrument"]) in _SINGLE_CHANNEL_INST:
            dual_role_candidates[(net["instrument"], net["addr"])].add(net["type"])
    ambiguous_dual_role: set[tuple[str, str]] = set()
    for key, roles in dual_role_candidates.items():
        instrument, addr = key
        if len(roles) > 1 and not any(
            s.get("instrument") == instrument and s.get("address") == addr
            for s in saved_nets
        ):
            ambiguous_dual_role.add(key)
            roles_str = ", ".join(sorted(roles))
            warnings.append(
                f"{instrument} at {addr} offers multiple roles ({roles_str}); "
                f"run `lager nets add` (or the TUI) to pick one — "
                f"this instrument is a single output that fills one role "
                f"at a time."
            )

    # Filter out nets that cannot or should not be created
    filtered_nets = []
    dup_single: set[tuple[str, str]] = set()
    dual_role_seen: set[tuple[str, str]] = set()
    ambiguous_seen: set[tuple[str, str]] = set()

    for net in all_possible_nets:
        # Skip if instrument family is blocked due to duplicates
        if net["instrument"] in duplicate_hubs:
            continue

        # Skip nets whose address cannot identify one physical device.
        if net["addr"] in ambiguous:
            ambiguous_seen.add((net["instrument"], net["addr"]))
            continue

        # Single-channel dual-role chips: skip fresh chips flagged ambiguous
        # in the pre-pass above (multiple candidate roles, no saved net —
        # user must pick one). Already holding a net: keep the remaining
        # role's candidate (the drivers switch the chip's mode automatically
        # per write, so a two-role setup works) and emit the dual-role
        # notice below instead of skipping it.
        if canonical_instrument(net["instrument"]) in _SINGLE_CHANNEL_INST:
            if (net["instrument"], net["addr"]) in ambiguous_dual_role:
                continue
            if any(s.get("instrument") == net["instrument"] and s.get("address") == net["addr"] for s in saved_nets):
                dual_role_seen.add((net["instrument"], net["addr"]))

        # Mode-exclusive chips (FT232H): once ANY role is saved on this
        # chip+address, every other role becomes unavailable because the
        # underlying hardware can only run one mode at a time. Also skip
        # chips flagged ambiguous in the pre-pass above (multiple candidate
        # roles, no saved net yet — user must pick interactively).
        if canonical_instrument(net["instrument"]) in _MODE_EXCLUSIVE_INST:
            key = (net["instrument"], net["addr"])
            if key in ambiguous_mode_excl:
                continue
            if any(
                s.get("instrument") == net["instrument"]
                and s.get("address") == net["addr"]
                for s in saved_nets
            ):
                dup_single.add(key)
                continue

        # Skip if duplicate debug net for same instrument/address.
        # Multi-channel FTDI: one debug net per (address, probe_channel),
        # since the user may want channel A for JTAG and channel B for a
        # second debug session. We compare the @suffix portion if present.
        if net["type"] == "debug":
            chan_suffix = _debug_channel_suffix(net["chan"])
            if any(
                s.get("role") == "debug" and
                s.get("instrument") == net["instrument"] and
                s.get("address") == net["addr"] and
                _debug_channel_suffix(s.get("pin") or s.get("channel")) == chan_suffix
                for s in saved_nets
            ):
                continue

        # Skip if exact duplicate of saved net exists.
        # UART dedup needs to handle two ``pin`` formats coexisting in the
        # same saved_nets file:
        #   * Legacy (pre per-tty enumeration): ``pin`` == USB serial, one
        #     net per chip — even multi-channel FT4232H got collapsed to a
        #     single entry. Treat any such net as claiming the WHOLE chip,
        #     so we don't double-add when the new scanner expands to one
        #     net per tty.
        #   * Current: ``pin`` == ``/dev/ttyUSB<N>`` path; one saved net per
        #     interface. Strict ``pin == pin`` match.
        if net["type"] == "uart":
            duplicate = False
            for s in saved_nets:
                if s.get("role") != "uart":
                    continue
                if s.get("instrument") != net["instrument"]:
                    continue
                if s.get("address") != net["addr"]:
                    continue
                saved_pin = s.get("pin")
                # Legacy form: pin == USB serial extracted from address.
                if saved_pin and saved_pin == _serial_from_visa_address(s.get("address")):
                    duplicate = True
                    break
                if saved_pin == net["pin"]:
                    duplicate = True
                    break
            if duplicate:
                continue
        else:
            if any(
                s.get("role") == net["type"] and
                s.get("instrument") == net["instrument"] and
                str(s.get("pin")) == str(net["chan"]) and
                s.get("address") == net["addr"]
                for s in saved_nets
            ):
                continue

        # Handle debug nets — prompt for device type. The chan starts as one
        # of ``"DEVICE_TYPE"`` (single-channel) or ``"DEVICE_TYPE@A"``/``@B``
        # (multi-channel FTDI). We replace the ``DEVICE_TYPE`` portion while
        # preserving the channel suffix so the OpenOCD backend can route it.
        if net["type"] == "debug" and "DEVICE_TYPE" in str(net["chan"]):
            chan_str = str(net["chan"])
            suffix = ""
            if "@" in chan_str:
                _, _, suffix = chan_str.partition("@")
                suffix = f"@{suffix}"
            channel_hint = f" (channel {suffix[1:]})" if suffix else ""
            device_type = click.prompt(
                f"Enter device type for debug net on {net['instrument']} at {net['addr']}{channel_hint}",
                type=str,
            )
            net["chan"] = f"{device_type}{suffix}"

        filtered_nets.append(net)

    # Assign names to filtered nets (only now that we know which will be created)
    taken = {saved_net.get("name", "") for saved_net in saved_nets}
    for net in filtered_nets:
        net["net"] = _next_free_net_name(_net_name_prefix(net["type"]), taken)
        taken.add(net["net"])

    # Generate warnings
    for inst in sorted(duplicate_hubs, key=_natural_sort_key):
        warnings.append(
            f"{inst}: the box offered the same channel twice for one device; "
            f"skipping that instrument. Re-run `lager instruments` to check it."
        )
    for inst, addr in sorted(dup_single, key=lambda x: _natural_sort_key(x[0])):
        warnings.append(f"{inst} at {addr} already has a net.")
    for inst, addr in sorted(ambiguous_seen, key=lambda x: _natural_sort_key(x[0])):
        warnings.append(describe_ambiguity(inst, addr))

    # Display warnings
    for warning in warnings:
        click.secho(f"Warning: {warning}", fg="yellow")

    # Dual-role notices: one per chip that still contributes a candidate.
    # A chip whose remaining role was filtered out anyway (e.g. a DP711
    # whose only channel is saved) gets no notice.
    for inst, addr in sorted(dual_role_seen, key=lambda x: _natural_sort_key(x[0])):
        if not any(n["instrument"] == inst and n["addr"] == addr for n in filtered_nets):
            continue
        saved_roles = "/".join(sorted({
            _canonical_role(s.get("role", ""))
            for s in saved_nets
            if s.get("instrument") == inst and s.get("address") == addr
        }))
        click.secho(dual_role_notice(inst, addr, saved_roles), fg="yellow", err=True)

    if not filtered_nets:
        click.secho("No new nets can be created. All possible nets already exist or are blocked.", fg="yellow")
        return

    # Show what would be created
    click.secho(f"\nFound {len(filtered_nets)} nets that can be created:", fg="green")
    for net in filtered_nets:
        # For UART nets, show the device path instead of port number
        if net['type'] == 'uart':
            # Find the device path from inst_list
            device_path = None
            for dev in inst_list:
                uart_channels = uart_channel_paths(
                    dev, dev.get("channels", {}).get("uart", []))
                if net.get('pin') in uart_channels:
                    device_path = dev.get("tty_path")
                    break
            path_display = f" ({device_path})" if device_path else ""
            click.echo(f"  - {net['net']} ({net['type']}) on {net['instrument']}{path_display}")
        else:
            click.echo(f"  - {net['net']} ({net['type']}) on {net['instrument']} channel {net['chan']}")

    # Confirm before proceeding
    if not yes:
        if not click.confirm(f"\nCreate all {len(filtered_nets)} nets on box {resolved_box}?"):
            click.secho("Aborted.", fg="yellow")
            return

    # Prepare nets for batch save
    nets_to_save = []
    for net in filtered_nets:
        net_record = {
            "name": net["net"],
            "role": net["type"],
            "address": net["addr"],
            "instrument": net["instrument"],
            "pin": net.get("pin", net["chan"]),  # Use 'pin' if present (UART), else 'chan'
        }
        # For UART nets, also include the channel (port number)
        if net["type"] == "uart" and "chan" in net:
            net_record["channel"] = net["chan"]
        nets_to_save.append(net_record)

    # Use batch save for better performance
    _save_nets_batch(ctx, resolved_box, nets_to_save)


# Keys a `nets add-batch` record may carry. Anything else is refused: a key
# this command does not read used to vanish without a word, which is how a
# record's `params` (custom LabJack pins, the FTDI channel) was lost (#516).
_BATCH_KEYS = ("name", "role", "channel", "address", "instrument", "params", "power_up")
# `params` keys that stand for a `nets add` pin option, and the option each is.
_BATCH_PIN_PARAMS = {param: signal for signal, param in
                     {**_I2C_PIN_PARAMS, **_SPI_PIN_PARAMS}.items()}
_BATCH_PARAM_KEYS = tuple(sorted(_BATCH_PIN_PARAMS)) + ("interface",)


def _batch_record_params(record: dict, role: str, instrument: str):
    """Validate a batch record's ``params`` as `nets add` validates the pin and
    ``--interface`` options. Returns ``(pin label or None, params or None)``.

    Raises LagerError. The pin label replaces the record's channel, as the pin
    options replace the CHANNEL argument of `nets add`.
    """
    params = record.get("params")
    if params is None:
        return None, None
    if not isinstance(params, dict):
        raise LagerError("'params' must be an object.")
    unknown = sorted(set(params) - set(_BATCH_PARAM_KEYS))
    if unknown:
        raise LagerError(
            f"unknown params key(s) {', '.join(unknown)}. Accepted: "
            f"{', '.join(_BATCH_PARAM_KEYS)}."
        )
    out: dict = {}
    label = None
    custom = _build_custom_pin_config(role, instrument, {
        _BATCH_PIN_PARAMS[key]: str(value)
        for key, value in params.items() if key in _BATCH_PIN_PARAMS
    })
    if custom is not None:
        out.update(custom["params"])
        label = custom["pin"]
    if params.get("interface") is not None:
        letter = _normalize_ftdi_interface(params["interface"])
        out.update(_ftdi_interface_params(role, instrument, letter) or {})
    return label, (out or None)


def _custom_param_value(name: str, raw: str, spec: dict):
    """Type one --param value per the driver's manifest; the box checks ranges."""
    kind = spec.get("type", "str")
    try:
        if kind == "int":
            return int(raw)
        if kind == "float":
            return parse_finite(raw)
        if kind == "bool":
            low = raw.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off"):
                return False
            raise ValueError
    except ValueError:
        raise click.UsageError(f"--param {name} must be {kind}, got '{raw}'")
    if kind == "choice" and raw not in spec.get("choices", []):
        raise click.UsageError(
            f"--param {name} must be one of {', '.join(spec.get('choices', []))}")
    return raw


@nets.command("add-custom", help="Add a net driven by a custom driver installed on the box")
@click.argument("name")
@click.argument("driver_type", metavar="TYPE")
@click.option("--param", "param_items", multiple=True, metavar="NAME=VALUE",
              help="A setting the driver defines; repeat for each "
                   "(see `lager drivers show TYPE`)")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def add_custom_cmd(ctx: click.Context, name: str, driver_type: str,
                   param_items: tuple, box: str | None) -> None:
    """
    The net's role is the driver type, so `lager TYPE NAME ACTION` and
    `lager custom NAME ACTION` both reach it. A setting that names another
    net (for example the UART net the instrument is wired to) must name an
    existing net of the role the driver asks for.
    """
    from ...core.custom_drivers import driver_request, forget_box_drivers

    resolved_box = _resolve_box(ctx, box)
    entry = driver_request(ctx, resolved_box, "GET", f"/drivers/{driver_type}")
    if entry.get("status") != "ok":
        click.secho(f"Error: driver '{driver_type}' failed to load on the box: "
                    f"{entry.get('error')}", fg="red", err=True)
        ctx.exit(1)
    specs = entry["manifest"].get("params", {})

    raw = {}
    for item in param_items:
        key, eq, value = item.partition("=")
        if not eq or not key:
            raise click.UsageError(f"--param takes NAME=VALUE, got '{item}'")
        raw[key.strip().replace("-", "_")] = value.strip()
    unknown = sorted(set(raw) - set(specs))
    if unknown:
        raise click.UsageError(
            f"Driver '{driver_type}' has no setting {', '.join(unknown)}. "
            f"Its settings: {', '.join(sorted(specs)) or 'none'}")
    missing = sorted(p for p, s in specs.items()
                     if s.get("required") and "default" not in s and p not in raw)
    if missing:
        raise click.UsageError(
            f"Driver '{driver_type}' needs --param for: {', '.join(missing)}")

    recs = _fetch_saved_nets(ctx, resolved_box)
    if any(r.get("name") == name for r in recs):
        click.secho(f"Error: a net named '{name}' already exists on this box.",
                    fg="red", err=True)
        ctx.exit(1)

    values = {}
    for pname, value in raw.items():
        spec = specs[pname]
        if spec.get("type") == "net":
            target = next((r for r in recs if r.get("name") == value), None)
            if target is None:
                click.secho(f"Error: --param {pname} names net '{value}', which does "
                            f"not exist on this box.", fg="red", err=True)
                ctx.exit(1)
            if target.get("role") != spec.get("role"):
                click.secho(f"Error: --param {pname} needs a {spec.get('role')} net, but "
                            f"'{value}' is a {target.get('role')} net.", fg="red", err=True)
                ctx.exit(1)
            values[pname] = value
        else:
            values[pname] = _custom_param_value(pname, value, spec)

    record = {"name": name, "role": driver_type,
              "instrument": f"custom:{driver_type}", "params": values}
    _save_net_http(ctx, resolved_box, record)
    forget_box_drivers(resolved_box)
    click.secho(f"Added custom net '{name}' ({driver_type}).", fg="green")
    click.echo(f"See its actions with: lager custom {name} --box <BOX>")


def _check_net_record(label: str, net_data: dict, instrument: str,
                      find_device, scan, *, like_add: bool = False
                      ) -> tuple[dict, list[str]]:
    """Check one net record the way `nets add` would, and build the record to save.

    Shared by `add-batch` and `apply`. *net_data* carries ``name``, ``role``,
    ``channel`` and ``address``, and may carry ``params`` and ``power_up``.
    *find_device(address)* returns the scanned instrument at that address or
    None; *scan()* returns the whole scan seen so far. Returns the record and
    the problems found, each prefixed with *label*. Nothing is raised: callers
    collect every problem before saving anything.

    *like_add* treats the channel as `nets add` does, where add-batch has
    always differed: a debug net's channel is the target chip, not one the
    scan lists, so it is not checked; and a type the instrument declares
    channel-less is saved with no channel.
    """
    problems: list[str] = []
    normalized_net = {
        "name": net_data["name"],
        # Legacy role tokens are normalized like nets-add ("supply" ->
        # "power-supply"); the saved string must be canonical.
        "role": _canonical_role(net_data["role"]),
        "address": net_data["address"],
        "pin": net_data["channel"],
        "instrument": instrument
    }
    batch_role = normalized_net["role"]
    uart_device_path = (batch_role == "uart"
                        and str(net_data["channel"]).startswith("/dev/"))
    if uart_device_path:
        normalized_net["device_path"] = net_data["channel"]

    acbus_problem = _ftdi_gpio_acbus_problem(batch_role, instrument,
                                             net_data["channel"])
    if acbus_problem:
        problems.append(f"{label}: {acbus_problem}")
    try:
        pin_label, params = _batch_record_params(net_data, batch_role, instrument)
    except LagerError as exc:
        problems.append(f"{label}: {exc.problem}")
        pin_label = params = None
    if pin_label:
        normalized_net["pin"] = pin_label
    if params:
        normalized_net["params"] = params
    if net_data.get("power_up") is not None:
        level = str(net_data["power_up"]).strip().lower()
        if level not in ("low", "high"):
            problems.append(f"{label}: power_up must be 'low' or 'high'.")
        else:
            problem = _power_up_problem(normalized_net)
            if problem:
                problems.append(f"{label}: power_up: {problem}")
            else:
                normalized_net["power_up"] = level

    # The role check `nets add` makes. An instrument the scan could not
    # name ("Unknown", absent hardware) and a uart device path skip it,
    # as they do there.
    if instrument != "Unknown" and not uart_device_path:
        allowed = INSTRUMENT_NET_MAP.get(canonical_instrument(instrument), [])
        if batch_role not in allowed:
            supported = (f" Supported: {', '.join(allowed)}." if allowed
                         else " No net types are defined for it.")
            problems.append(
                f"{label}: instrument '{instrument}' does not support net "
                f"type '{batch_role}'.{supported}"
            )

    # The ambiguity check `nets add` makes, when the scan saw the device.
    scanned = None if uart_device_path else find_device(net_data["address"])
    if scanned is not None and net_data["address"] in ambiguous_addresses(scan()):
        problems.append(
            f"{label}: {describe_ambiguity(instrument, net_data['address'])}")

    # Reject a channel the present hardware does not offer, the way
    # `nets add` does. Deliberately narrow:
    #
    #   * only when the device is actually in the scan. This command is
    #     built to provision a box whose instruments are absent or named
    #     by bare IP, and _get_instrument_from_address already falls back
    #     to "Unknown" for those. Rejecting what we cannot see would break
    #     that, fleet-wide, for hardware unrelated to the U3.
    #   * never for uart, whose channels are per-device tty paths rather
    #     than the static list (see uart_channel_paths).
    #
    # What it does catch is the case this exists for: a hand-written
    # record naming a pin the instrument cannot drive, which used to be
    # saved without complaint and fail at first use.
    if like_add and batch_role != "debug" and pin_label is None and scanned is not None:
        if (scanned.get("channels") or {}).get(batch_role) == []:
            normalized_net["pin"] = CHANNEL_LESS
    if batch_role != "uart" and pin_label is None and not (
            like_add and batch_role == "debug"):
        dev = scanned
        role_chans = (dev.get("channels") or {}).get(batch_role) if dev else None
        if isinstance(role_chans, list) and role_chans:
            if str(net_data["channel"]) not in [str(ch) for ch in role_chans]:
                detail = (
                    f"{label}: channel "
                    f"'{net_data['channel']}' is not valid for role "
                    f"'{batch_role}' on {instrument}. Valid: "
                    f"{', '.join(str(ch) for ch in role_chans)}"
                )
                hint = _channel_rejection_hint(
                    instrument, batch_role, net_data["channel"])
                if hint:
                    detail = f"{detail}\n    {hint}"
                problems.append(detail)

    return normalized_net, problems


@nets.command("add-batch", help="Add multiple nets from a JSON file")
@click.argument("json_file", type=click.File("r"))
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def create_batch_cmd(ctx: click.Context, json_file, box: str | None) -> None:
    """
    Create multiple nets from a JSON file containing an array of net definitions.

    JSON format:
    [
        {
            "name": "net1",
            "role": "gpio",
            "channel": "1",
            "address": "192.168.1.100"
        },
        {
            "name": "net2",
            "role": "adc",
            "channel": "2",
            "address": "192.168.1.100"
        }
    ]

    A record may also carry "instrument", and "params" with the values the
    `nets add` options set: sda_pin/scl_pin (i2c) or cs_pin/clk_pin/mosi_pin/
    miso_pin (spi) for custom LabJack pins, and interface (A-D) for an FTDI
    channel. Any other key is refused.
    """
    resolved_box = _resolve_box(ctx, box)

    try:
        nets_data = json.load(json_file)
    except json.JSONDecodeError as e:
        click.secho(f"Invalid JSON in file: {e}", fg="red", err=True)
        ctx.exit(1)

    if not isinstance(nets_data, list):
        click.secho("JSON file must contain an array of net definitions", fg="red", err=True)
        ctx.exit(1)

    if not nets_data:
        click.secho("No nets found in JSON file", fg="yellow", err=True)
        return

    # One instrument scan for the whole batch; look up by address locally.
    # Lazy + failure-tolerant: batches that provide "instrument" for every
    # net never need the scan.
    _instrument_cache: list | None = None

    def _get_scanned_device(address: str) -> dict | None:
        """The scanned record for *address*, or None when it is not present.

        Shares the one lazy scan with _get_instrument_from_address. A batch
        run against a box that is down, or naming hardware that is unplugged,
        gets None here and keeps its pre-0.46.1 behavior.
        """
        nonlocal _instrument_cache
        if _instrument_cache is None:
            try:
                _instrument_cache = _fetch_instruments(ctx, resolved_box)
            except (SystemExit, Exception):
                _instrument_cache = []
        for inst in _instrument_cache:
            if inst.get("address") == address:
                return inst
        return None

    def _get_instrument_from_address(address: str, fallback_instrument: str = "Unknown") -> str:
        inst = _get_scanned_device(address)
        return inst.get("name", "Unknown") if inst else fallback_instrument

    # Validate and normalize each net in the batch
    normalized_nets = []
    # Rejections are collected, not raised in the loop, and nothing is saved
    # while any exist: telling the user about record 3 and hiding record 7
    # would cost them a second run to find the next one. (The save itself
    # still goes record by record, so a failed PUT can leave a partial batch.)
    channel_errors: list[str] = []

    for i, net_data in enumerate(nets_data):
        if not isinstance(net_data, dict):
            click.secho(f"Net {i+1}: must be an object", fg="red", err=True)
            ctx.exit(1)

        required_fields = ["name", "role", "channel", "address"]
        for field in required_fields:
            if field not in net_data:
                click.secho(f"Net {i+1}: missing required field '{field}'", fg="red", err=True)
                ctx.exit(1)

        label = f"Net {i+1} ('{net_data['name']}')"
        unknown_keys = sorted(set(net_data) - set(_BATCH_KEYS))
        if unknown_keys:
            channel_errors.append(
                f"{label}: unknown key(s) {', '.join(unknown_keys)}. add-batch "
                f"reads {', '.join(_BATCH_KEYS)}. Add a debug script afterwards "
                f"with `lager nets set-script`."
            )

        # Look up instrument if not provided
        instrument = net_data.get("instrument")
        if not instrument:
            instrument = _get_instrument_from_address(net_data["address"], "Unknown")

        normalized_net, problems = _check_net_record(
            label, net_data, instrument, _get_scanned_device,
            lambda: _instrument_cache or [])
        channel_errors.extend(problems)

        normalized_nets.append(normalized_net)

    if channel_errors:
        for detail in channel_errors:
            click.secho(detail, fg="red", err=True)
        click.secho("No nets were saved.", fg="red", err=True)
        ctx.exit(1)

    # Use batch save for better performance
    _save_nets_batch(ctx, resolved_box, normalized_nets)


# --------------------------------------------------------------------------- #
# Bench files: apply / diff / export.                                         #
#                                                                             #
# The logic lives in bench_file.py, which never talks to the box; these       #
# commands fetch the instrument scan and the saved nets and hand them in.     #
# --------------------------------------------------------------------------- #

def _load_and_resolve(ctx: click.Context, resolved_box: str, bench_path: str):
    """Load *bench_path* and resolve it against this Box. Exits on any problem."""
    from . import bench_file as bf
    from ...errors import die
    try:
        bench = bf.load(bench_path)
    except LagerError as exc:
        die(exc.problem)
    scan = _fetch_instruments(ctx, resolved_box)
    resolved = bf.resolve(bench, scan)
    if resolved.problems:
        die(f"{bench_path} does not fit {resolved_box}; nothing was changed:\n  "
            + "\n  ".join(resolved.problems),
            details={"problems": resolved.problems})
    return bench, resolved.records, scan


def _diff_payload(diff) -> dict:
    return {
        "matches": diff.matches,
        "missing": [r["name"] for r in diff.missing],
        "extra": [r.get("name") for r in diff.extra],
        "changed": [{"name": want["name"], "fields": {
            key: {"file": file_value, "box": box_value}
            for key, (box_value, file_value) in fields.items()}}
            for want, _have, fields in diff.changed],
        "same": [r["name"] for r in diff.same],
        "ignored": [{"name": r.get("name"), "reason": why} for r, why in diff.ignored],
    }


def _print_diff(diff, *, verb_missing: str = "not on the Box") -> None:
    from . import bench_file as bf
    for rec in diff.missing:
        click.secho(f"  + {rec['name']} ({rec['role']}): {verb_missing}", fg="green")
    for rec in diff.extra:
        click.secho(f"  - {rec.get('name')} ({rec.get('role')}): on the Box, not in "
                    f"the file", fg="red")
    for want, _have, fields in diff.changed:
        click.secho(f"  ~ {want['name']} ({want['role']}):", fg="yellow")
        for key, (box_value, file_value) in fields.items():
            click.echo(f"      {key}: Box {bf.describe_value(key, box_value)}, "
                       f"file {bf.describe_value(key, file_value)}")
    for rec, why in diff.ignored:
        click.echo(f"  . {rec.get('name')} ({rec.get('role')}): left alone; {why}")


@nets.command("diff", help="Compare a bench file with the nets on the box")
@click.argument("bench_file", type=click.Path(dir_okay=False))
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print the comparison as JSON")
@click.pass_context
def diff_cmd(ctx: click.Context, bench_file: str, box: str | None, as_json: bool) -> None:
    """
    Show how the nets on the box differ from BENCH_FILE, changing nothing.

    Each net in the file is found on this box by its instrument's name, so
    the same file fits any box with the same instruments. Exits 0 when they
    match and 1 when they differ.
    """
    from . import bench_file as bf
    resolved_box = _resolve_box(ctx, box, read_only=True)
    _bench, wanted, scan = _load_and_resolve(ctx, resolved_box, bench_file)
    diff = bf.compare(wanted, _fetch_saved_nets(ctx, resolved_box), scan)
    if as_json:
        from ...output import echo_json
        echo_json(_diff_payload(diff))
    elif diff.matches:
        click.secho(f"The nets on {resolved_box} match {bench_file} "
                    f"({len(diff.same)} nets).", fg="green")
        _print_diff(diff)
    else:
        click.echo(f"{resolved_box} differs from {bench_file}:")
        _print_diff(diff)
    if not diff.matches:
        ctx.exit(1)


@nets.command("apply", help="Create the nets in a bench file on the box")
@click.argument("bench_file", type=click.Path(dir_okay=False))
@click.option("--box", help="Lager Box name or IP")
@click.option("--force", is_flag=True,
              help="Replace nets that differ and delete nets the file does not list")
@click.option("--yes", is_flag=True,
              help="Do not ask before replacing nets (--force) or switching USB hub ports")
@click.pass_context
def apply_cmd(ctx: click.Context, bench_file: str, box: str | None, force: bool,
              yes: bool) -> None:
    """
    Make the nets on the box match BENCH_FILE.

    The whole file is checked against this box's instruments first; nothing
    is saved while any net has a problem. Nets the file lists that the box
    lacks are created. If any net on the box differs from the file, or is
    not in it, apply changes nothing and lists the differences, unless
    --force is given: then those nets are replaced or deleted. --force is
    refused while someone else has the box locked.

    When the box has two or more uart adapters of one model, nets that name
    the hub port powering their adapter ('usb') are told apart by switching
    those ports, after asking; every port is put back as it was.

    Router and custom-driver nets are left alone.
    """
    from . import bench_file as bf
    resolved_box = _resolve_box(ctx, box)
    _bench, wanted, scan = _load_and_resolve(ctx, resolved_box, bench_file)
    saved = _fetch_saved_nets(ctx, resolved_box)
    diff = bf.compare(wanted, saved, scan)

    if diff.matches:
        click.secho(f"The nets on {resolved_box} already match {bench_file}.", fg="green")
        return

    conflicts = bool(diff.extra or diff.changed)
    if conflicts and not force:
        from ...errors import die
        from ...output import wants_json
        if not wants_json():
            click.echo(f"{resolved_box} already has nets that differ from {bench_file}:",
                       err=True)
            _print_diff(diff, verb_missing="would be created")
        die(f"{resolved_box} has nets that differ from {bench_file}; nothing was changed.",
            fixes=["Run with --force to replace and delete them."],
            details=_diff_payload(diff))

    from ...output import confirm
    if conflicts:
        click.echo(f"Changes to {resolved_box}:")
        _print_diff(diff, verb_missing="will be created")
        confirm("Replace and delete these nets?", yes=yes, declined_message="Aborted.")

    # uart nets on identical adapters, told apart by switching hub ports.
    switched = ([(want, have) for want, have, _f in diff.changed if want.get("_pending")]
                + [(rec, None) for rec in diff.missing if rec.get("_pending")])
    if switched:
        hub_ports = sorted({want["usb_net"] for want, _ in switched})
        click.echo(
            f"{len(switched)} uart net(s) are on adapters this Box cannot tell apart. "
            f"Lager will turn off USB hub port(s) {', '.join(hub_ports)} and turn "
            f"them on one at a time to see which adapter is which, then put each "
            f"port back as it was. Anything else powered from those ports loses "
            f"power meanwhile.")
        confirm("Switch these hub ports?", yes=yes, declined_message="Aborted.")

    # Deletes first, so a net that changes type does not stand beside its old self.
    for rec in diff.extra:
        _box_request(ctx, resolved_box, "DELETE",
                     f"/nets/{_quote(str(rec.get('name')), safe='')}",
                     params={"role": rec.get("role")})
    # The hub-port nets the switching uses are ordinary nets, saved here first.
    for want, have, _fields in diff.changed:
        if not want.get("_pending"):
            _save_net_http(ctx, resolved_box, bf.merge_for_replace(want, have))
    for rec in diff.missing:
        if not rec.get("_pending"):
            _save_net_http(ctx, resolved_box, rec)
    if switched:
        _identify_uart_adapters(ctx, resolved_box, switched)
    _forget_cached_debug_nets(resolved_box)

    parts = [f"{len(diff.missing)} created"]
    if conflicts:
        parts += [f"{len(diff.changed)} replaced", f"{len(diff.extra)} deleted"]
    click.secho(f"Applied {bench_file} to {resolved_box}: {', '.join(parts)}.",
                fg="green")


# How long to wait for adapters to drop off USB after their hub ports are
# turned off, and for one to appear after its port is turned on.
_SWITCH_SETTLE_S = 3.0
_SWITCH_APPEAR_TIMEOUT_S = 20.0
_SWITCH_POLL_S = 1.0


def _usb_port(ctx: click.Context, box: str, net: str, action: str) -> str:
    """Run one `lager usb` action on a hub-port net; returns the port state."""
    result = _box_request(ctx, box, "POST", "/usb/command",
                          json_body={"netname": net, "action": action})
    return str((result or {}).get("state") or "")


def _adapter_ttys(scan: list, model: str) -> set:
    from . import bench_file as bf
    return {tty for d in scan if canonical_instrument(d.get("name")) == model
            for tty in bf._uart_ports(d)}


def _identify_uart_adapters(ctx: click.Context, box: str, switched: list) -> None:
    """Find which adapter each uart net is on by switching hub ports, and save it.

    All the hub ports named are turned off; then, one net at a time, its port
    is turned on and the adapter whose ports appear is that net's. The net is
    saved while its adapter is the one that just appeared, so the Box records
    that adapter's USB identity (including the physical socket), which is how
    it finds it from then on. Every port is put back as it was, whatever
    happens.
    """
    import time
    from . import bench_file as bf
    from ...errors import die

    hub_ports = sorted({want["usb_net"] for want, _ in switched})
    before = {port: _usb_port(ctx, box, port, "state") for port in hub_ports}
    try:
        for port in hub_ports:
            _usb_port(ctx, box, port, "disable")
        time.sleep(_SWITCH_SETTLE_S)
        scan = _fetch_instruments(ctx, box)
        known = {m: _adapter_ttys(scan, m) for m in {w["_model"] for w, _ in switched}}

        for want, have in switched:
            model = want["_model"]
            _usb_port(ctx, box, want["usb_net"], "enable")
            deadline = time.monotonic() + _SWITCH_APPEAR_TIMEOUT_S
            appeared: list = []
            while True:
                scan = _fetch_instruments(ctx, box)
                appeared = [d for d in scan
                            if canonical_instrument(d.get("name")) == model
                            and bf._uart_ports(d)
                            and not set(bf._uart_ports(d)) & known[model]]
                if appeared or time.monotonic() >= deadline:
                    break
                time.sleep(_SWITCH_POLL_S)
            if not appeared:
                die(f"No {want['instrument']} appeared when hub port "
                    f"'{want['usb_net']}' was turned on, so '{want['name']}' was not "
                    f"saved.",
                    fixes=[f"Check that the adapter for '{want['name']}' is plugged "
                           f"into the port '{want['usb_net']}' switches."])
            if len(appeared) > 1:
                die(f"More than one {want['instrument']} appeared when hub port "
                    f"'{want['usb_net']}' was turned on, so '{want['name']}' was not "
                    f"saved.",
                    fixes=["Give each adapter its own hub port."])
            device = appeared[0]
            ports = bf._uart_ports(device)
            if want["_port"] >= len(ports):
                die(f"'{want['name']}': the {device.get('name')} on hub port "
                    f"'{want['usb_net']}' has {len(ports)} uart port(s); there is no "
                    f"port {want['_port']}.")
            record = bf.finish_pending(want, device)
            if have is not None:
                record = bf.merge_for_replace(record, have)
            _save_net_http(ctx, box, record)
            known[model] |= set(ports)
            click.echo(f"'{want['name']}' is the {device.get('name')} on hub port "
                       f"'{want['usb_net']}' ({ports[want['_port']]}).")
    finally:
        for port, state in before.items():
            if state not in ("enabled", "disabled"):
                shown = state or "no answer"
                click.echo(f"Hub port '{port}' was in an unknown state ({shown}) "
                           f"before; it is left as it is now.", err=True)
                continue
            action = "enable" if state == "enabled" else "disable"
            try:
                _usb_port(ctx, box, port, action)
            except (SystemExit, Exception):
                click.echo(f"Could not put hub port '{port}' back ({action}); "
                           f"run `lager usb {port} {action}`.", err=True)


@nets.command("export", help="Write the nets on the box as a bench file")
@click.option("-o", "--output", "output", type=click.Path(dir_okay=False),
              help="File to write; debug scripts go in a scripts/ folder beside it. "
                   "Default: print to the terminal")
@click.option("--summary", default=None, help="One-line summary to put in the file")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def export_cmd(ctx: click.Context, output: str | None, summary: str | None,
               box: str | None) -> None:
    """
    Write the box's nets as a bench file. Applying it to the same box changes
    nothing; applying it to another box with the same instruments creates the
    same nets there.

    Instrument addresses are left out unless the box has two of the same
    model, so the file is not tied to this box.
    """
    from . import bench_file as bf
    resolved_box = _resolve_box(ctx, box, read_only=True)
    saved = _fetch_saved_nets(ctx, resolved_box)
    scan = _fetch_instruments(ctx, resolved_box)
    result = bf.export(saved, scan, summary=summary)

    from ...errors import die
    from ...output import echo_json, warn, wants_json
    for name, why in result.skipped:
        warn(f"Left out '{name}': {why}.")
    for message in result.warnings:
        warn(message)
    if result.scripts and not output:
        die("Some debug nets have scripts, which are written as files.",
            fixes=["Give --output FILE."])
    if not output:
        if wants_json():
            echo_json(result.doc)  # JSON is YAML too: apply reads it
        else:
            click.echo(bf.dump(result.doc), nl=False)
        return
    text = bf.dump(result.doc)
    if output:
        base = os.path.dirname(os.path.abspath(output))
        for rel, data in result.scripts.items():
            path = os.path.join(base, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(data)
        with open(output, "w", encoding="utf-8") as fh:
            fh.write(text)
        from ...output import emit
        summary_data = {"output": output, "nets": len(result.doc["nets"]),
                        "scripts": sorted(result.scripts),
                        "skipped": [n for n, _ in result.skipped]}
        emit(summary_data, lambda d: click.secho(
            f"Wrote {d['nets']} nets to {output}"
            + (f" and {len(d['scripts'])} script(s) to "
               f"{os.path.join(os.path.dirname(output) or '.', 'scripts')}"
               if d["scripts"] else "") + ".", fg="green"))


# --------------------------------------------------------------------------- #
# Debug-script commands.                                                      #
#                                                                             #
# `set-script` / `show-script` / `remove-script` handle both J-Link scripts   #
# and OpenOCD .cfg/.tcl files: the backend is auto-detected from the probe   #
# VID and the file extension/content, with `--backend jlink|openocd` as the  #
# explicit override.                                                          #
#                                                                             #
# Mutual exclusivity (KISS): a debug net carries *either* `jlink_script` or  #
# `openocd_config`, never both. `set-script` clears the other field when it  #
# writes; the caller sees a yellow notice so no data goes missing silently.  #
# --------------------------------------------------------------------------- #


def _load_debug_net(ctx: click.Context, resolved_box: str, name: str) -> dict:
    """Fetch the named debug net or click-exit with a useful message."""
    recs = _fetch_saved_nets(ctx, resolved_box)

    target = next((r for r in recs if r.get("name") == name), None)
    if not target:
        from ...core.net_helpers import missing_net_error
        available = [r.get("name") for r in recs if r.get("role") == "debug"]
        missing_net_error(resolved_box, name, "debug", available).die()

    if target.get("role") != "debug":
        from ...errors import die
        from ... import exit_codes
        die(f"Net '{name}' is a '{target.get('role')}' net, not a debug net.",
            exit_code=exit_codes.USAGE)

    return target


def _set_debug_script_impl(
    ctx: click.Context,
    name: str,
    script_path: str,
    box: Optional[str],
    backend: Optional[str],
) -> None:
    """Shared body of ``set-script``.

    ``backend`` is the user's explicit override (``'jlink'`` / ``'openocd'``
    / ``None``). When unset, the backend is derived from the probe VID and
    the file's extension/content; if the two disagree the caller is forced
    to pick one with ``--backend`` so we never silently misroute the write.
    """
    import base64

    resolved_box = _resolve_box(ctx, box)
    target = _load_debug_net(ctx, resolved_box, name)

    display_name, raw_bytes = _read_debug_script_input(script_path)

    probe_be = _probe_backend_for_net(target)
    file_be = _sniff_script_backend(display_name, raw_bytes)
    chosen, reason, _mismatch = _choose_script_backend(
        explicit=backend, probe=probe_be, file=file_be,
    )

    if chosen is None:
        click.secho(reason, fg="red", err=True)
        ctx.exit(1)

    field = _FIELD_FOR_BACKEND[chosen]
    cleared_field, cleared_bytes = _clear_other_script_field(target, field)

    target[field] = base64.b64encode(raw_bytes).decode("ascii")
    _save_net_http(ctx, resolved_box, target)

    if cleared_field:
        size = f"{cleared_bytes} bytes" if cleared_bytes >= 0 else "unknown size"
        click.secho(
            f"Cleared existing {cleared_field} ({size}) — a debug net holds "
            f"only one of jlink_script / openocd_config at a time.",
            fg="yellow",
        )
    click.secho(
        f"{_BACKEND_LABEL[chosen]} set on debug net '{name}' on box "
        f"{resolved_box} ({reason}).",
        fg="green",
    )
    _warn_if_script_defines_init_target(chosen, raw_bytes)


# ``int InitTarget(void)``, ``InitTarget()``, with or without a return type and
# across line breaks. Deliberately loose: a false positive costs one warning
# line, a false negative costs a bench.
_INIT_TARGET_RE = re.compile(rb"\bInitTarget\s*\(", re.IGNORECASE)


def _warn_if_script_defines_init_target(backend: str, raw_bytes: bytes) -> None:
    """Warn when a J-Link script defines ``InitTarget()``.

    A user `.JLinkScript` REPLACES J-Link's built-in per-device
    ``InitTarget()``, per function rather than per file. On an nRF5340 that
    built-in is what brings the DAP up on a blank or protected part -- measured
    at ~425 ms of real work after a chip erase, against ~3 us for a stub that
    just returns. Displaced, the attach that follows an erase fails, and since
    ``flash`` erases by default a single scripted flash can leave the part blank
    and the net unusable.

    Not an error: a script that genuinely needs custom target init is a real use
    case. But whoever writes one has to do the bring-up themselves, and nothing
    else in the tooling says so. Issue #195.
    """
    if backend != _BACKEND_JLINK or not _INIT_TARGET_RE.search(raw_bytes):
        return
    click.secho(
        "Warning: this script defines InitTarget(), which REPLACES J-Link's "
        "built-in target init for this device.\n"
        "  On nRF-family parts that built-in is what brings up a blank or "
        "protected target, so a flash\n"
        "  (which erases first) can leave the part unattachable. Your "
        "InitTarget() must do that bring-up\n"
        "  itself. A script that does not define InitTarget() leaves the "
        "built-in in place.",
        fg="yellow", err=True,
    )


def _show_debug_script_impl(
    ctx: click.Context,
    name: str,
    box: Optional[str],
    backend: Optional[str],
) -> None:
    """Shared body of ``show-script``.

    If ``backend`` is set, only that backend's field is considered. Without
    a backend filter we show whichever field is populated.
    """
    import base64

    resolved_box = _resolve_box(ctx, box, read_only=True)
    target = _load_debug_net(ctx, resolved_box, name)

    has_jlink = bool(target.get("jlink_script"))
    has_openocd = bool(target.get("openocd_config"))

    if backend == _BACKEND_JLINK:
        candidates = [(_BACKEND_JLINK, has_jlink)]
    elif backend == _BACKEND_OPENOCD:
        candidates = [(_BACKEND_OPENOCD, has_openocd)]
    else:
        candidates = [(_BACKEND_JLINK, has_jlink), (_BACKEND_OPENOCD, has_openocd)]

    from ...errors import die
    from ... import exit_codes
    available = [be for be, present in candidates if present]
    if not available:
        wanted = _BACKEND_LABEL.get(backend, "debug script")
        die(f"Net '{name}' does not have a {wanted} attached.",
            exit_code=exit_codes.NOT_FOUND)

    if len(available) > 1:
        # Defensive: should never happen after set-script enforces exclusivity,
        # but legacy records may have both fields. Ask the user to disambiguate
        # rather than silently picking one.
        die(f"Net '{name}' has both jlink_script and openocd_config set "
            "(legacy record). Pass --backend jlink|openocd to choose.",
            exit_code=exit_codes.USAGE)

    chosen = available[0]
    field = _FIELD_FOR_BACKEND[chosen]
    raw = base64.b64decode(target[field])
    from ...output import echo_json, errors_as_json, emit
    if errors_as_json():
        try:
            emit({"name": name, "backend": chosen, "bytes": len(raw),
                  "script": raw.decode("utf-8")})
        except UnicodeDecodeError:
            emit({"name": name, "backend": chosen, "bytes": len(raw),
                  "script_base64": target[field]})
        return
    click.echo(
        f"# {_BACKEND_LABEL[chosen]}, {len(raw)} bytes", err=True,
    )
    try:
        click.echo(raw.decode("utf-8"))
    except UnicodeDecodeError:
        # Binary content (shouldn't happen for .cfg/.JLinkScript but be safe):
        # write raw bytes to stdout so redirection still produces an exact copy.
        import sys
        sys.stdout.buffer.write(raw)


def _remove_debug_script_impl(
    ctx: click.Context,
    name: str,
    box: Optional[str],
    backend: Optional[str],
) -> None:
    """Shared body of ``remove-script``."""
    resolved_box = _resolve_box(ctx, box)
    target = _load_debug_net(ctx, resolved_box, name)

    has_jlink = bool(target.get("jlink_script"))
    has_openocd = bool(target.get("openocd_config"))

    if backend == _BACKEND_JLINK:
        wanted = [("jlink_script", has_jlink)]
    elif backend == _BACKEND_OPENOCD:
        wanted = [("openocd_config", has_openocd)]
    else:
        wanted = [("jlink_script", has_jlink), ("openocd_config", has_openocd)]

    present = [f for f, exists in wanted if exists]
    if not present:
        label = _BACKEND_LABEL.get(backend, "debug script")
        click.secho(
            f"Net '{name}' does not have a {label} attached.",
            fg="yellow",
        )
        return

    for field in present:
        del target[field]
    _save_net_http(ctx, resolved_box, target)

    removed = ", ".join(present)
    click.secho(
        f"Removed {removed} from debug net '{name}' on box {resolved_box}.",
        fg="green",
    )


_BACKEND_CLICK_CHOICE = click.Choice([_BACKEND_JLINK, _BACKEND_OPENOCD])


@nets.command(
    "set-script",
    short_help="Attach a J-Link/OpenOCD script to a debug net",
    help="Attach a J-Link script or OpenOCD .cfg/.tcl to a debug net. "
    "Backend is auto-detected from the probe VID and the file extension; "
    "use SCRIPT_PATH='-' to read from stdin.",
)
@click.argument("name")
@click.argument("script_path")
@click.option(
    "--backend", "backend", type=_BACKEND_CLICK_CHOICE, default=None,
    help="Force a specific backend instead of auto-detecting. Required when "
    "the detected probe and file backends disagree.",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def set_script_cmd(
    ctx: click.Context, name: str, script_path: str,
    backend: Optional[str], box: Optional[str],
) -> None:
    """Attach a J-Link script or OpenOCD .cfg/.tcl to an existing debug net.

    The file is stored on the box and used automatically during connect,
    flash, erase, and reset operations. A debug net only carries one script
    at a time; if the other field is already populated, it is cleared (with
    a yellow notice on stderr so nothing disappears silently).

    Pass ``SCRIPT_PATH='-'`` to read from stdin, e.g.::

        cat custom.cfg | lager nets set-script SWD - --box <BOX>
    """
    _set_debug_script_impl(ctx, name, script_path, box, backend)


@nets.command(
    "remove-script",
    short_help="Remove a debug net's J-Link/OpenOCD script",
    help="Remove the J-Link script or OpenOCD config attached to a debug net.",
)
@click.argument("name")
@click.option(
    "--backend", "backend", type=_BACKEND_CLICK_CHOICE, default=None,
    help="Only remove the named backend's script (default: remove whichever is set).",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def remove_script_cmd(
    ctx: click.Context, name: str, backend: Optional[str], box: Optional[str],
) -> None:
    _remove_debug_script_impl(ctx, name, box, backend)


@nets.command(
    "show-script",
    short_help="Show a debug net's J-Link/OpenOCD script",
    help="Display the J-Link script or OpenOCD config attached to a debug net.",
)
@click.argument("name")
@click.option(
    "--backend", "backend", type=_BACKEND_CLICK_CHOICE, default=None,
    help="Only show the named backend's script (default: show whichever is set).",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def show_script_cmd(
    ctx: click.Context, name: str, backend: Optional[str], box: Optional[str],
) -> None:
    """Print the script attached to a debug net.

    Script content goes to stdout (so ``> out.cfg`` works); a one-line
    "# OpenOCD config, N bytes" banner goes to stderr so interactive use
    tells you what you're looking at without polluting redirects.
    """
    _show_debug_script_impl(ctx, name, box, backend)


@nets.command("state", help="Show live hardware state for all saved nets")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output as raw JSON")
@click.pass_context
def state_cmd(ctx: click.Context, box: str | None, as_json: bool) -> None:
    """Query every net's current hardware state and display it alongside
    the standard net listing.

    Each instrument is probed in parallel on the box; the result is a brief
    one-line summary per net (e.g. ``enabled``, ``HIGH (1)``,
    ``CH1/on/3.30V/0.12A``).  Roles without a live probe show ``–``.
    """
    from ...output import wants_json
    as_json = wants_json(as_json)
    resolved_box = _resolve_box(ctx, box)
    records = _fetch_saved_nets(ctx, resolved_box)

    # Fetch live state from /nets/state (box-side parallel probes).
    state_map: dict[str, str | None] = {}
    # Why a net has no state. Absent on boxes older than this field; the
    # display and the JSON both have to read as they did before in that case.
    reason_map: dict[str, str] = {}
    # The machine-readable half of the same answer, where the box sent one.
    # Never required: an older box sends no codes and everything below falls
    # back to printing `reason`, which is what it did before this existed.
    code_map: dict[str, str] = {}
    state_list = _fetch_net_state(resolved_box)
    if state_list is None:
        from ...output import warn
        warn("Note: this box does not support 'lager nets state' "
             "(requires box version 0.34.0 or later). Update with: lager update")
    elif isinstance(state_list, list):
        for entry in state_list:
            name = entry.get("name", "")
            state_map[name] = entry.get("state")
            reason = entry.get("reason")
            if reason:
                reason_map[name] = reason
                code = entry.get("reason_code")
                if code:
                    code_map[name] = code

    if as_json:
        merged = []
        for rec in records:
            name = rec.get("name", "")
            item = {**rec, "live_state": state_map.get(name)}
            if name in reason_map:
                item["live_state_reason"] = reason_map[name]
            if name in code_map:
                item["live_state_reason_code"] = code_map[name]
            merged.append(item)
        from ...output import echo_json, emit
        echo_json({"nets": merged})
        return

    _display_table(records, state_map=state_map, reason_map=reason_map,
                   code_map=code_map)


@nets.command("show", help="Show full details of a saved net")
@click.argument("name")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output as raw JSON")
@click.pass_context
def show_cmd(
    ctx: click.Context,
    name: str,
    box: str | None,
    as_json: bool,
) -> None:
    """Display all fields of a net."""
    from ... import exit_codes
    from ...output import wants_json
    as_json = wants_json(as_json)
    resolved_box = _resolve_box(ctx, box, read_only=True)

    recs = _fetch_saved_nets(ctx, resolved_box)

    target = next((r for r in recs if r.get("name") == name), None)
    if not target:
        if as_json:
            from ...errors import LagerError
            raise LagerError(f"Net '{name}' not found on {resolved_box}.",
                             fixes=["See the saved nets: lager nets"],
                             exit_code=exit_codes.NOT_FOUND)
        click.secho(f"Net '{name}' not found on {resolved_box}.", fg="yellow")
        ctx.exit(exit_codes.NOT_FOUND)

    if as_json:
        click.echo(json.dumps(_without_descriptions(target), indent=2))
        return

    click.secho(f"Net: {target.get('name', '')}", bold=True)
    click.echo(f"  Type:       {target.get('role', '')}")
    click.echo(f"  Instrument: {target.get('instrument', '')}")
    # ``pin`` is overloaded across roles: device@channel for debug, USB
    # serial or /dev path for uart, GPIO/ADC pin name elsewhere. The old
    # blanket "Channel:" label hid real misconfigurations (e.g. a UART
    # net whose ``pin`` was the integer "2" instead of an FTDI USB
    # serial). Show the role-appropriate label so misuse is visible.
    click.echo(f"  {_pin_label_for_role(target.get('role')):<12}{target.get('pin', '')}")
    click.echo(f"  Address:    {target.get('address', '')}")

    if target.get("jlink_script"):
        click.echo("  Script:     (J-Link script attached)")

    if target.get("openocd_config"):
        click.echo("  OpenOCD:    (OpenOCD config attached)")

    if target.get("power_up"):
        click.echo(f"  Power-up:   {str(target['power_up']).upper()}")

