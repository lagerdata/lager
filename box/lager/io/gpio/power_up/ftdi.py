# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
FTDI power-up backend: the box keeps the level, because the part keeps nothing.

At power-up an FT232H/FT2232H/FT4232H brings every ADBUS pin up as an input
with an internal pull-up, so a load wired to a gpio net sees HIGH. The part
has no stored power-up state for those pins (its EEPROM can fix some ACBUS
pins for good, but cannot give a switchable pin a default), so the declared
level lives on the box, in ``RECORD_FILE``, and the GPIO driver drives it when
it finds a channel at its power-up state (see ``FT232HGPIO._open_channel``):
the declared level wins over the last level lager set.

hardware_service's power-up watch (``lager.power_up_watch``) opens every
such channel as soon as the part is back on USB (``reconcile_part``). Until
then the pins sit HIGH; a pull-down on a line that switches a load is the only
cover for that window.

Only ADBUS pins (AD0-AD7) can declare a level: the driver drives the channel
in asynchronous bit-bang mode, which reaches the low byte only. A channel that
also carries an i2c, spi, uart or debug net cannot have one either: those take
the channel out of bit-bang mode, so no level would hold.

Record format, keyed exactly as the GPIO driver's output cache
(``<serial>:<channel>:<pin>``)::

    {"FT1234:A:3": {"level": "low", "net": "PUMP"}}
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict, Optional

from .base import PowerUpBackend, PowerUpError, iter_declared, normalize_level, public

RECORD_FILE = os.environ.get("LAGER_FTDI_POWER_UP_RECORD",
                             "/etc/lager/ftdi_power_up.json")

#: ADBUS is the low byte; the bit-bang driver reaches nothing above it.
ADBUS_WIDTH = 8

_CHANNELS = "ABCD"


# ---------------------------------------------------------------------------
# The record (also read by the GPIO driver)
# ---------------------------------------------------------------------------

def load_record(path: Optional[str] = None) -> Dict[str, Any]:
    """Every declared level the box keeps, keyed ``serial:channel:pin``."""
    path = path or RECORD_FILE
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(v, dict) and v.get("level") in ("low", "high")}


def save_record(data: Dict[str, Any], path: Optional[str] = None) -> None:
    path = path or RECORD_FILE
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".ftdi_power_up.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def levels_for_channel(prefix: str, path: Optional[str] = None) -> Dict[int, str]:
    """``{pin: "low"|"high"}`` declared on one channel (``prefix`` = ``"serial:A:"``)."""
    out: Dict[int, str] = {}
    for key, entry in load_record(path).items():
        if not key.startswith(prefix):
            continue
        try:
            pin = int(key[len(prefix):])
        except ValueError:
            continue
        if 0 <= pin < ADBUS_WIDTH:
            out[pin] = entry["level"]
    return out


# ---------------------------------------------------------------------------
# Save-time checks
# ---------------------------------------------------------------------------

def _pin_number(pin) -> Optional[int]:
    from lager.exceptions import GPIOBackendError
    from lager.io.gpio.ft232h_gpio import FT232HGPIO
    try:
        return FT232HGPIO._parse_pin(pin)
    except GPIOBackendError:
        return None


def _channel_of(record: Dict[str, Any]):
    """``(serial or address, channel letter)``: which part and channel a net is on."""
    from lager.nets.net import _ftdi_address_parts
    from lager.util.ftdi_url import FtdiUrlError, parse_interface

    address = record.get("address") or ""
    serial, _pid, url = _ftdi_address_parts(address)
    try:
        index = parse_interface((record.get("params") or {}).get("interface"))
    except FtdiUrlError:
        index = None
    return (serial or url or address), _CHANNELS[index or 0]


def _backstop_armed() -> bool:
    try:
        from lager import power_up_watch
        return bool(power_up_watch.status().get("armed"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------

class FTDIBackend(PowerUpBackend):
    family = "ftdi"
    label = "FTDI"
    storage = "host"
    coverage = ("The part stores nothing: its pins come up as pulled-up inputs (HIGH) "
                "until hardware_service drives the declared levels, once the part is "
                "back on USB. A pull-down on the line is the only cover until then.")

    def validate(self, record, nets=()):
        name = record.get("name")
        pin = _pin_number(record.get("pin"))
        if pin is None:
            return f"'{name}' has no valid FTDI pin"
        if pin >= ADBUS_WIDTH:
            return (f"'{name}' is on an ACBUS pin; an FTDI power-up level can only be "
                    f"declared on AD0-AD7")
        here = _channel_of(record)
        for other in nets or ():
            if other.get("role") == "gpio" or other.get("name") == name:
                continue
            if not self._is_ftdi(other.get("instrument")):
                continue
            if _channel_of(other) == here:
                return (f"'{name}' shares its FTDI channel with the {other.get('role')} "
                        f"net '{other.get('name')}', which takes the channel out of GPIO "
                        f"mode, so no power-up level would hold")
        return None

    @staticmethod
    def _is_ftdi(instrument) -> bool:
        from . import family_for
        family = family_for(instrument)
        return family is not None and family.name == "ftdi"

    @staticmethod
    def _resolve(nets):
        """``(entries, drivers, keys)`` for one FTDI part's declared nets.

        Each pin is identified by ``slot`` = channel index * 8 + ADBUS bit, so
        two channels of one part never collide.
        """
        from lager.io.gpio import dispatcher as _disp
        from lager.io.gpio.ft232h_gpio import FT232HGPIO

        entries, drivers = [], {}
        for net in nets:
            name = net["name"]
            level = normalize_level(net.get("power_up"))
            if level is None:
                continue
            drv, _pin = _disp._dispatcher._resolve_net_and_driver(name)
            if not isinstance(drv, FT232HGPIO):
                raise PowerUpError(
                    f"net '{name}' is on a {type(drv).__name__}, not an FTDI GPIO channel")
            if drv._pin_num >= ADBUS_WIDTH:
                raise PowerUpError(
                    f"net '{name}' is on an ACBUS pin; an FTDI power-up level can only "
                    f"be declared on AD0-AD7")
            slot = (drv._interface or 0) * ADBUS_WIDTH + drv._pin_num
            entries.append((slot, level, name))
            drivers[slot] = drv
        return entries, drivers

    @staticmethod
    def _learn_serials(drivers):
        """Probe each channel once, changing nothing: ``{url: latency}``.

        Gives every driver its part's serial (the record is keyed by it) and
        tells whether the channel is still held at the levels lager left.
        Raises if the part is not on USB.
        """
        # Group by URL before probing: learning a serial changes a driver's
        # URL, so a second net on the same channel would no longer match.
        channels = {}
        for drv in drivers.values():
            channels.setdefault(drv._build_url(), []).append(drv)
        latencies = {}
        for url, group in channels.items():
            latency, serial = group[0]._probe_channel(url)
            if latency is None and serial is None:
                raise PowerUpError(f"FTDI part at {url} is not on USB")
            for drv in group:
                if serial and not drv._serial:
                    drv._serial = serial
            latencies[url] = latency
        return latencies

    def _plan(self, declared, drivers, latencies, path=None):
        from lager.io.gpio.ft232h_gpio import HOLD_LATENCY

        record = load_record(path)
        keys = {slot: drv._get_cache_key() for slot, drv in drivers.items()}
        parts = {key.split(":", 1)[0] + ":" for key in keys.values()}
        stale = sorted(k for k in record
                       if any(k.startswith(p) for p in parts) and k not in keys.values())
        any_drv = next(iter(drivers.values()))

        def dio_name(slot):
            drv = drivers[slot]
            channel = _CHANNELS[drv._interface or 0]
            return f"AD{drv._pin_num}" if channel == "A" else f"{channel}:AD{drv._pin_num}"

        pins = {slot: {"dio_name": dio_name(slot), "declared": level,
                       "stored": (record.get(keys[slot]) or {}).get("level") or "none"}
                for slot, level in sorted(declared.items())}
        return {
            "model": "FT" + str(any_drv._product).upper(),
            "serial": any_drv._serial,
            "pins": pins,
            "stale": stale,
            # Whether every channel is still driven as lager left it. False
            # means the part was power-cycled and nothing has opened it since:
            # its pins are at their pulled-up power-up state right now.
            "held": all(lat == HOLD_LATENCY for lat in latencies.values()),
            "in_sync": (not stale
                        and all(p["stored"] == p["declared"] for p in pins.values())),
            # Whether hardware_service's power-up watch is running: without it
            # the levels are driven only when lager next opens the channel.
            "backstop": _backstop_armed(),
            "_keys": keys,
        }

    def run(self, mode, nets, allow_undeclared=False, path=None):
        entries, drivers = self._resolve(list(nets or []))
        if not entries:
            return {"model": None, "pins": [], "in_sync": True, "written": False}
        declared, names = iter_declared(entries)
        latencies = self._learn_serials(drivers)
        plan = self._plan(declared, drivers, latencies, path)
        plan["written"] = False
        if mode == "plan" or plan["in_sync"]:
            return public(plan, names)

        # Drive first, then record: a drive that fails leaves the record as
        # it was, so the record never claims a level nothing has applied.
        for slot, level in sorted(declared.items()):
            drivers[slot].output(1 if level == "high" else 0)
        record = load_record(path)
        for key in plan["stale"]:
            record.pop(key, None)
        for slot, level in declared.items():
            record[plan["_keys"][slot]] = {"level": level, "net": names[slot]}
        save_record(record, path)

        after = self._plan(declared, drivers, self._learn_serials(drivers), path)
        after["written"] = True
        return public(after, names)


BACKEND = FTDIBackend()


# ---------------------------------------------------------------------------
# Backstop: drive declared levels as soon as a part is back on USB
# ---------------------------------------------------------------------------

def declared_groups(nets):
    """``{device_id: [net, ...]}`` for the FTDI gpio nets that declare a level."""
    from lager.nets.device_identity import physical_device_id

    groups: Dict[str, list] = {}
    for rec in nets or ():
        if rec.get("role") != "gpio" or not FTDIBackend._is_ftdi(rec.get("instrument")):
            continue
        try:
            if normalize_level(rec.get("power_up")) is None:
                continue
        except ValueError:
            continue
        device_id = physical_device_id("gpio", rec.get("instrument") or "", rec)
        groups.setdefault(device_id, []).append(rec)
    return groups


def _fresh_usb_view():
    """Make the next probe see the bus as it is now.

    After a re-plug, pyusb's shared libusb context can still list the part at
    its old address (no udevd in the box container), and pyftdi caches its
    own copy on top (see ``lager.util.ftdi_usb``).
    """
    from lager.util import ftdi_usb
    try:
        if ftdi_usb._shared_context_is_stale():
            ftdi_usb._refresh_context()
            return
    except Exception:
        pass
    try:
        from pyftdi.usbtools import UsbTools
        UsbTools.flush_cache()
    except Exception:
        pass


def reconcile_part(recs) -> Dict[str, str]:
    """Drive the declared levels on every power-cycled channel of one part.

    Called by hardware_service's power-up watcher, under the part's device
    lock. A channel still at ``HOLD_LATENCY`` was not power-cycled and is left
    alone. Any other channel is opened, which drives its declared levels
    (``FT232HGPIO._apply_declared_levels``), then released again, so the
    watcher never keeps a claim a ``lager python`` script may need.

    Returns ``{channel url: "held" | "driven" | "absent" | "error: ..."}``.
    """
    from lager.io.gpio import dispatcher as _disp
    from lager.io.gpio.ft232h_gpio import FT232HGPIO, HOLD_LATENCY

    _fresh_usb_view()
    channels: Dict[str, Any] = {}
    for rec in recs:
        try:
            drv, _pin = _disp._dispatcher._resolve_net_and_driver(rec.get("name"))
        except Exception as exc:
            channels.setdefault(f"net {rec.get('name')}", f"error: {exc}")
            continue
        if isinstance(drv, FT232HGPIO):
            channels.setdefault(drv._build_url(), drv)

    outcome: Dict[str, str] = {}
    for url, drv in channels.items():
        if isinstance(drv, str):
            outcome[url] = drv
            continue
        latency, _serial = drv._probe_channel(url)
        if latency is None and _serial is None:
            outcome[url] = "absent"
            continue
        if latency == HOLD_LATENCY:
            outcome[url] = "held"
            continue
        # A controller cached from before the power cycle holds a handle to a
        # device that no longer exists; drop it so the open starts fresh.
        FT232HGPIO._release_channel(url)
        try:
            drv._ensure_open()
        except Exception as exc:
            outcome[url] = f"error: {exc}"
            continue
        finally:
            FT232HGPIO._release_channel(url)
        outcome[url] = "driven"
    return outcome
