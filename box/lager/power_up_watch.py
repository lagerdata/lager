# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Drive declared power-up levels as soon as an instrument is back on USB.

An FTDI part stores no power-up state: after a power cycle its pins are
pulled-up inputs, so a load wired to a gpio net sees HIGH. The GPIO driver
drives a net's declared level the next time it opens the channel
(``lager.io.gpio.power_up.ftdi``), but nothing opens it until a lager command
runs. This watcher, a daemon thread in hardware_service, closes that gap: it
reconciles every part with declared levels at startup and again whenever an
FTDI part arrives on the bus.

Arrival is seen two ways:

* kernel uevents (Linux): a ``NETLINK_KOBJECT_UEVENT`` socket bound to the
  kernel's own group. The box container gets these even though no udevd runs
  there. Reaction time is the USB enumeration itself.
* polling: the FTDI devices on the bus (``usb_sysfs.enumerate_usb_devices``,
  which the macOS host agent swaps for its I/O Registry reader), compared by
  bus address. This is the only source on macOS and where the socket cannot be
  bound, and a slower safety net beside the uevents.

A part that cannot be driven yet (the bus still settling, a ``lager python``
script holding the channel) is retried with backoff.

Even so the pins are undriven from power-on until the part enumerates and is
reconciled. A pull-down on a line that switches a load is the only cover for
that window.
"""
from __future__ import annotations

import logging
import os
import select
import socket
import threading
import time
from typing import Callable, Dict, Optional

logger = logging.getLogger(__name__)

FTDI_VID = "0403"
NETLINK_KOBJECT_UEVENT = 15
_KERNEL_GROUP = 1

#: Poll interval with no uevent socket (macOS, a blocked socket).
POLL_S = float(os.environ.get("LAGER_POWER_UP_POLL_S", "1.0"))
#: Poll interval beside a working uevent socket: a safety net only.
SAFETY_POLL_S = float(os.environ.get("LAGER_POWER_UP_SAFETY_POLL_S", "5.0"))
#: Delays before retrying a part that could not be driven.
RETRY_S = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def parse_uevent(raw: bytes) -> Optional[Dict[str, str]]:
    """The environment of one kernel uevent, or None for anything else.

    A kernel uevent is ``ACTION@DEVPATH\\0KEY=VALUE\\0...``. udevd's own
    rebroadcasts start with ``libudev\\0`` and are ignored (none reach the
    kernel group anyway).
    """
    if not raw or raw.startswith(b"libudev\0"):
        return None
    head, _, rest = raw.partition(b"\0")
    if b"@" not in head:
        return None
    env: Dict[str, str] = {}
    for item in rest.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def is_ftdi_arrival(env: Optional[Dict[str, str]]) -> bool:
    """True for an FTDI USB device being added or bound."""
    if not env:
        return False
    if env.get("SUBSYSTEM") != "usb" or env.get("DEVTYPE") != "usb_device":
        return False
    if env.get("ACTION") not in ("add", "bind"):
        return False
    vid = env.get("PRODUCT", "").split("/", 1)[0].lower()
    return vid.lstrip("0") == FTDI_VID.lstrip("0")


def open_uevent_socket():
    """A socket on the kernel's uevent group, or None where there is none."""
    family = getattr(socket, "AF_NETLINK", None)
    if family is None:
        return None
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
        sock.bind((0, _KERNEL_GROUP))
    except OSError as exc:
        logger.info("power-up watch: no kernel uevents (%s); polling", exc)
        return None
    return sock


def ftdi_snapshot() -> frozenset:
    """``{(pid, busnum, devnum, serial)}`` for every FTDI part on the bus.

    Looked up on the module at call time, so the macOS agent's replacement
    reader is the one used there.
    """
    from lager.util import usb_sysfs
    return frozenset((d.get("pid"), d.get("busnum"), d.get("devnum"), d.get("serial"))
                     for d in usb_sysfs.enumerate_usb_devices(vid=FTDI_VID))


def default_reconcile(lock_for=None, nets=None) -> Dict[str, Dict[str, str]]:
    """Reconcile every FTDI part with declared levels.

    Every part, not only the one that arrived: a part whose nets carry no
    serial cannot be matched to an arrival, and a part that was not
    power-cycled costs one probe and is left alone. Each part is handled under
    its ``/invoke`` device lock. Returns ``{device_id: {channel: outcome}}``.
    """
    from lager.io.gpio.power_up import ftdi
    from lager.nets.net import Net

    if nets is None:
        nets = Net.get_local_nets()
    results: Dict[str, Dict[str, str]] = {}
    for device_id, recs in sorted(ftdi.declared_groups(nets).items()):
        lock = lock_for(device_id) if lock_for else None
        if lock is not None and not lock.acquire(timeout=5.0):
            results[device_id] = {"*": "error: device busy"}
            continue
        try:
            results[device_id] = ftdi.reconcile_part(recs)
        except Exception as exc:
            results[device_id] = {"*": f"error: {exc}"}
        finally:
            if lock is not None:
                lock.release()
    return results


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------

class PowerUpWatcher:
    """The hardware_service thread. Every collaborator is injectable for tests."""

    def __init__(self, reconcile: Callable = default_reconcile, lock_for=None,
                 snapshot: Callable[[], frozenset] = ftdi_snapshot,
                 uevents: Callable = open_uevent_socket,
                 poll_s: Optional[float] = None, safety_poll_s: Optional[float] = None,
                 retry_s=RETRY_S, clock=time.monotonic):
        self._reconcile = reconcile
        self._lock_for = lock_for
        self._snapshot = snapshot
        self._open_uevents = uevents
        self._poll_s = POLL_S if poll_s is None else poll_s
        self._safety_poll_s = SAFETY_POLL_S if safety_poll_s is None else safety_poll_s
        self._retry_s = tuple(retry_s)
        self._clock = clock
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()
        self._retry_at: Optional[float] = None
        self._retry_n = 0
        self.armed = False
        self.source: Optional[str] = None
        self.last: Dict[str, Dict[str, str]] = {}
        self.last_at: Optional[float] = None

    # -- lifecycle --------------------------------------------------------------
    def start(self) -> "PowerUpWatcher":
        self._thread = threading.Thread(target=self._run, name="power-up-watch",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def status(self) -> Dict[str, object]:
        with self._state_lock:
            return {"armed": self.armed, "source": self.source,
                    "last": dict(self.last), "retry_pending": self._retry_at is not None}

    # -- loop ---------------------------------------------------------------------
    def _run(self) -> None:
        sock = None
        try:
            sock = self._open_uevents()
            self.source = "uevent" if sock is not None else "poll"
            interval = self._safety_poll_s if sock is not None else self._poll_s
            try:
                seen = self._snapshot()
            except Exception:
                logger.exception("power-up watch: first bus read failed")
                seen = frozenset()
            self._reconcile_now("startup")
            self.armed = True
            logger.info("power-up watch armed (%s)", self.source)
            while not self._stop.is_set():
                arrived = self._wait(sock, self._timeout(interval))
                try:
                    now = self._snapshot()
                except Exception:
                    logger.exception("power-up watch: bus read failed")
                    continue
                new = now - seen
                seen = now
                if new or arrived:
                    self._reconcile_now("arrival")
                elif self._retry_at is not None and self._clock() >= self._retry_at:
                    self._reconcile_now("retry")
        except Exception:
            logger.exception("power-up watch stopped")
        finally:
            self.armed = False
            if sock is not None:
                sock.close()

    def _timeout(self, interval: float) -> float:
        if self._retry_at is None:
            return interval
        return max(0.0, min(interval, self._retry_at - self._clock()))

    def _wait(self, sock, timeout: float) -> bool:
        """Sleep up to ``timeout``; True if an FTDI arrival uevent came in."""
        if sock is None:
            self._stop.wait(timeout)
            return False
        try:
            ready, _, _ = select.select([sock], [], [], timeout)
        except (OSError, ValueError):
            self._stop.wait(timeout)
            return False
        arrived = False
        while ready:
            try:
                raw = sock.recv(65536, socket.MSG_DONTWAIT)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            if is_ftdi_arrival(parse_uevent(raw)):
                arrived = True
        if arrived:
            # The kernel announces the device before userspace can open it
            # reliably; a short settle avoids a first attempt that fails.
            self._stop.wait(0.05)
        return arrived

    def _reconcile_now(self, reason: str) -> None:
        try:
            results = self._reconcile(self._lock_for)
        except Exception as exc:
            logger.exception("power-up watch: reconcile failed")
            results = {"*": {"*": f"error: {exc}"}}
        failed = any(str(v).startswith("error") or v == "absent"
                     for channels in results.values() for v in channels.values())
        with self._state_lock:
            self.last = results
            self.last_at = self._clock()
            if failed and self._retry_n < len(self._retry_s):
                self._retry_at = self._clock() + self._retry_s[self._retry_n]
                self._retry_n += 1
            else:
                self._retry_at = None
                self._retry_n = 0
        if results:
            logger.info("power-up watch (%s): %s", reason, results)


_WATCHER: Optional[PowerUpWatcher] = None


def start(lock_for=None) -> Optional[PowerUpWatcher]:
    """Start the process's watcher once. ``LAGER_POWER_UP_WATCH=0`` disables it."""
    global _WATCHER
    if os.environ.get("LAGER_POWER_UP_WATCH", "1") == "0":
        logger.info("power-up watch disabled by LAGER_POWER_UP_WATCH=0")
        return None
    if _WATCHER is None:
        _WATCHER = PowerUpWatcher(lock_for=lock_for).start()
    return _WATCHER


def status() -> Dict[str, object]:
    """The watcher's state, or ``{"armed": False}`` when this process runs none."""
    if _WATCHER is None:
        return {"armed": False, "source": None}
    return _WATCHER.status()
