# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
The box's running console captures, one per net, in the HTTP server process.

Captures are opt-in. One starts on the first console read of a net
(:func:`get_or_start`), or at server start for a saved uart net with
``"console": true`` (:func:`autostart`). An idle capture stops itself after
:data:`~lager.console.capture.IDLE_TIMEOUT_S` unless it is persistent.

Anything else in this process that opens a port exclusively calls
:func:`pause_for` first and :func:`resume` afterwards, so it finds the port
free exactly as it did before captures existed.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from .capture import ConsoleCapture, UartSource

logger = logging.getLogger(__name__)

_captures: dict = {}
_lock = threading.Lock()


class UnknownConsole(LookupError):
    """No net of a console-capable role has this name."""


def _forget(capture: ConsoleCapture) -> None:
    with _lock:
        if _captures.get(capture.name) is capture:
            del _captures[capture.name]


def _default_source_factory(name: str):
    """Build the capture source for *name*: a saved uart net, or ``DEBUGNET:rttN``."""
    from .rtt_source import make_rtt_source
    try:
        rtt = make_rtt_source(name)
    except LookupError as e:
        raise UnknownConsole(str(e)) from e
    if rtt is not None:
        return rtt
    from lager.protocols.uart.dispatcher import _resolve_net_and_driver, UARTBackendError
    try:
        driver = _resolve_net_and_driver(name, {})
    except UARTBackendError as e:
        raise UnknownConsole(str(e)) from e
    return UartSource(driver)


#: Swapped out by tests.
source_factory: Callable[[str], object] = _default_source_factory


def get(name: str) -> Optional[ConsoleCapture]:
    with _lock:
        cap = _captures.get(name)
    return cap if cap is not None and cap.alive else None


def get_or_start(name: str, *, persistent: bool = False) -> ConsoleCapture:
    """The running capture of *name*, starting it if needed.

    Raises :class:`UnknownConsole` for a name that is not a uart net, and
    ``FileNotFoundError`` when the net's device is not attached.
    """
    with _lock:
        cap = _captures.get(name)
        if cap is not None and cap.alive:
            cap.touch()
            if persistent:
                cap.persistent = True
            return cap
    source = source_factory(name)
    with _lock:
        cap = _captures.get(name)
        if cap is not None and cap.alive:
            cap.touch()
            return cap
        cap = ConsoleCapture(name, source, persistent=persistent, on_stop=_forget)
        _captures[name] = cap
    cap.start()
    return cap


def all_captures() -> list:
    with _lock:
        return [c for c in _captures.values() if c.alive]


def stop(name: str) -> bool:
    cap = get(name)
    if cap is None:
        return False
    cap.stop()
    _forget(cap)
    return True


def stop_all() -> None:
    for cap in all_captures():
        try:
            cap.stop(wait=1.0)
        except Exception:  # noqa: BLE001
            logger.exception('console %s: stop failed', cap.name)
    with _lock:
        _captures.clear()


def _matches(cap: ConsoleCapture, name: Optional[str], device_path: Optional[str]) -> bool:
    if name is not None and cap.name == name:
        return True
    path = getattr(cap.source, 'device_path', None)
    return bool(device_path) and path == device_path


def pause_for(lease_id: str, *, name: Optional[str] = None,
              device_path: Optional[str] = None, reason: str = '',
              pid: Optional[int] = None) -> list:
    """Pause every capture reading net *name* or device *device_path*.

    Returns the names of the captures paused (empty when none was running,
    the common case). Waits until each has closed its port.
    """
    paused = []
    for cap in all_captures():
        if _matches(cap, name, device_path):
            if not cap.pause(lease_id, reason=reason, pid=pid):
                logger.warning('console %s: port not released in time for %s',
                               cap.name, lease_id)
            paused.append(cap.name)
    return paused


def resume(lease_id: str) -> list:
    """Release *lease_id* on every capture that holds it."""
    return [cap.name for cap in all_captures() if cap.resume(lease_id)]


def autostart(nets: Optional[list] = None) -> list:
    """Start a persistent capture for each saved uart net with ``console: true``.

    Failures are logged, never raised: a missing adapter must not stop the
    HTTP server from starting. Returns the names started.
    """
    if nets is None:
        try:
            from lager.core import get_saved_nets
            nets = get_saved_nets()
        except Exception:  # noqa: BLE001
            logger.exception('console autostart: could not read saved nets')
            return []
    started = []
    for rec in nets or []:
        if not isinstance(rec, dict) or rec.get('role') != 'uart':
            continue
        if rec.get('console') is not True:
            continue
        name = rec.get('name')
        if not isinstance(name, str) or not name:
            continue
        try:
            get_or_start(name, persistent=True)
            started.append(name)
        except Exception as e:  # noqa: BLE001
            logger.warning('console autostart: %s not started: %s', name, e)
    return started
