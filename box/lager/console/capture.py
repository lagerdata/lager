# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
One captured console: a reader thread that copies a device's output into a
:class:`~lager.console.buffer.ConsoleBuffer`.

The capture is the port's only reader while it runs, so any number of
clients can read the console at once. It gives the port up whenever
something else needs it exclusively (``lager uart``, a script's
``UARTNet.connect()``): that caller takes a *pause lease*, the capture closes
the port, and it reopens the port when the last lease is released. A lease
taken on behalf of a process (``pid``) is also released when that process
exits, so a script that never says "done" cannot hold the console forever.

Writes go through a *write lease*: one holder at a time may write; a second
holder is refused with :class:`WriteInUse` until the first holder's lease
expires (``WRITE_LEASE_TTL_S`` after its last write) or is released.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Optional

from .buffer import ConsoleBuffer, DEFAULT_MAX_BYTES

logger = logging.getLogger(__name__)

#: A capture nobody has read or written for this long stops itself, unless it
#: is persistent (the saved net has ``console: true``).
IDLE_TIMEOUT_S = 600.0
#: How long a writer keeps the write lease after its last write.
WRITE_LEASE_TTL_S = 30.0
#: How often a capture that could not open its port tries again.
OPEN_RETRY_S = 2.0
#: How often pause leases held for a process are checked against that process.
PID_CHECK_S = 1.0
#: How long pause() waits for the reader to let go of the port.
PAUSE_WAIT_S = 3.0
#: How long a re-enumerating device gets before the capture waits it out
#: with OPEN_RETRY_S instead.
RECONNECT_TIMEOUT_S = 60.0

RUNNING = 'running'
PAUSED = 'paused'
WAITING = 'waiting'          # the port could not be opened; retrying
RECONNECTING = 'reconnecting'
STOPPED = 'stopped'


class ConsoleError(Exception):
    """Base class for console capture errors."""


class WriteInUse(ConsoleError):
    def __init__(self, held_by: str):
        super().__init__(f'another client is writing to this console: {held_by}')
        self.held_by = held_by


class ConsoleNotRunning(ConsoleError):
    """The port is not open (paused, waiting or stopped), so it cannot be written."""


def pid_alive(pid: int) -> bool:
    """True when *pid* is a live process this one can see."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class UartSource:
    """The capture's view of a UART net: open, read, write, close, heal.

    Wraps a :class:`~lager.protocols.uart.uart_bridge.UARTBridge` so the
    capture keeps the bridge's re-enumeration handling (``is_device_gone``,
    ``reconnect``) instead of growing its own.
    """

    kind = 'uart'

    def __init__(self, driver):
        self.driver = driver

    @property
    def device_path(self) -> Optional[str]:
        return getattr(self.driver, 'device_path', None)

    @property
    def line_ending(self) -> bytes:
        return getattr(self.driver, 'line_ending_bytes', b'\n')

    def describe(self) -> dict:
        return {'kind': self.kind, 'device_path': self.device_path,
                'baudrate': getattr(self.driver, 'baudrate', None)}

    def open(self) -> None:
        self.driver._connect()

    def read(self) -> bytes:
        conn = self.driver.serial_conn
        waiting = conn.in_waiting
        return conn.read(min(waiting, 4096) if waiting else 1)

    def write(self, data: bytes) -> None:
        self.driver.serial_conn.write(data)
        self.driver.serial_conn.flush()

    def close(self) -> None:
        self.driver._cleanup()

    def is_gone(self, exc: Exception) -> bool:
        return self.driver.is_device_gone(exc)

    def reconnect(self, stop_check) -> bool:
        return self.driver.reconnect(stop_check=stop_check,
                                     total_timeout=RECONNECT_TIMEOUT_S)


class ConsoleCapture:
    """A running capture of one console."""

    def __init__(self, name: str, source, *, persistent: bool = False,
                 max_bytes: int = DEFAULT_MAX_BYTES,
                 idle_timeout: float = IDLE_TIMEOUT_S,
                 on_stop: Optional[Callable[['ConsoleCapture'], None]] = None,
                 pid_alive_fn: Callable[[int], bool] = pid_alive):
        self.name = name
        self.source = source
        self.persistent = persistent
        self.idle_timeout = idle_timeout
        self.buffer = ConsoleBuffer(max_bytes=max_bytes)
        self._on_stop = on_stop
        self._pid_alive = pid_alive_fn
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._released = threading.Event()   # set while the port is closed
        self._released.set()
        self._leases: dict = {}
        self._writer: Optional[str] = None
        self._writer_expires = 0.0
        self.state = WAITING
        self.last_error: Optional[str] = None
        self.started_at = time.time()
        self.last_access = time.monotonic()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> 'ConsoleCapture':
        self._thread = threading.Thread(
            target=self._run, name=f'console-{self.name}', daemon=True)
        self._thread.start()
        return self

    def stop(self, wait: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def touch(self) -> None:
        self.last_access = time.monotonic()

    def wait_running(self, timeout: float = 2.0) -> bool:
        """Wait up to *timeout* seconds for the port to be open."""
        deadline = time.monotonic() + timeout
        while self.state != RUNNING and time.monotonic() < deadline:
            if not self.alive or self._paused():
                break
            time.sleep(0.02)
        return self.state == RUNNING

    # ------------------------------------------------------------------
    # Pause leases
    # ------------------------------------------------------------------

    def pause(self, lease_id: str, *, reason: str = '', pid: Optional[int] = None,
              wait: float = PAUSE_WAIT_S) -> bool:
        """Close the port until *lease_id* is released.

        Returns True once the port is closed (False if the reader did not let
        go within *wait* seconds). Idempotent per lease.
        """
        with self._lock:
            self._leases[lease_id] = {'reason': reason, 'pid': pid,
                                      'since': time.time()}
        self._wake.set()
        return self._released.wait(wait)

    def resume(self, lease_id: str) -> bool:
        """Release *lease_id*. Returns True if it was held."""
        with self._lock:
            held = self._leases.pop(lease_id, None) is not None
        if held:
            self._wake.set()
        return held

    def leases(self) -> list:
        with self._lock:
            return [{'id': k, **v} for k, v in self._leases.items()]

    def _reap_dead_leases(self) -> None:
        with self._lock:
            dead = [k for k, v in self._leases.items()
                    if v.get('pid') is not None and not self._pid_alive(v['pid'])]
            for k in dead:
                self._leases.pop(k, None)
        for k in dead:
            logger.info('console %s: pause lease %s ended with its process', self.name, k)

    def _paused(self) -> bool:
        with self._lock:
            return bool(self._leases)

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def write_state(self) -> str:
        """The state a write sees: a held pause lease counts as paused at once,
        whatever the reader thread has got round to reporting in self.state."""
        with self._lock:
            return PAUSED if self._leases else self.state

    def _port_label(self) -> str:
        """The device path, for a client-facing message, or the net name."""
        return getattr(self.source, 'device_path', None) or self.name

    def writer(self) -> Optional[str]:
        with self._lock:
            if self._writer and time.monotonic() < self._writer_expires:
                return self._writer
            return None

    def release_write(self, holder: str) -> bool:
        with self._lock:
            if self._writer == holder:
                self._writer = None
                return True
            return False

    def write(self, holder: str, data: bytes, *, newline: bool = False) -> int:
        """Write *data* as *holder*, taking or renewing the write lease."""
        holder = holder or 'anonymous'
        with self._lock:
            current = self.writer()
            if current is not None and current != holder:
                raise WriteInUse(current)
            # A held lease means the port is closed or about to be, whatever
            # the reader thread has got round to reporting in self.state.
            state = self.write_state()
            if state != RUNNING:
                raise ConsoleNotRunning(
                    f"console '{self.name}' is {state}; it cannot be written now")
            self._writer = holder
            self._writer_expires = time.monotonic() + WRITE_LEASE_TTL_S
            payload = bytes(data) + (self.source.line_ending if newline else b'')
            self.source.write(payload)
        self.touch()
        return len(payload)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def status(self) -> dict:
        out = {
            'net': self.name,
            'state': self.state,
            'persistent': self.persistent,
            'source': self.source.describe(),
            'started_at': round(self.started_at, 3),
            'idle_seconds': round(time.monotonic() - self.last_access, 1),
            'writer': self.writer(),
            'pauses': self.leases(),
            'buffer': self.buffer.stats(),
        }
        if self.last_error:
            out['last_error'] = self.last_error
        return out

    # ------------------------------------------------------------------
    # The reader thread
    # ------------------------------------------------------------------

    def _set_state(self, state: str, note: Optional[str] = None) -> None:
        if state != self.state:
            logger.info('console %s: %s -> %s', self.name, self.state, state)
            self.state = state
            if note:
                self.buffer.mark(note)

    def _close_source(self) -> None:
        try:
            self.source.close()
        except Exception as e:  # noqa: BLE001 -- closing is best effort
            logger.debug('console %s: close failed: %s', self.name, e)
        self._released.set()

    def _idle(self) -> bool:
        return (not self.persistent and self.idle_timeout > 0
                and time.monotonic() - self.last_access > self.idle_timeout)

    def _run(self) -> None:
        is_open = False
        last_pid_check = 0.0
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if now - last_pid_check >= PID_CHECK_S:
                    self._reap_dead_leases()
                    last_pid_check = now
                if self._idle():
                    logger.info('console %s: idle, stopping', self.name)
                    break

                if self._paused():
                    if is_open:
                        self._close_source()
                        is_open = False
                    reasons = ', '.join(sorted({l['reason'] or l['id'] for l in self.leases()}))
                    self._set_state(PAUSED, f'capture paused: {reasons}')
                    self._wake.wait(PID_CHECK_S)
                    self._wake.clear()
                    continue

                if not is_open:
                    try:
                        # Under the lock, re-checking for a lease: pause()
                        # adds its lease under the same lock, so a pause either
                        # lands before this check (no open) or after the port
                        # is marked taken (pause() then waits for the close).
                        with self._lock:
                            if self._leases:
                                continue
                            self._released.clear()
                            self.source.open()
                        is_open = True
                        self.last_error = None
                        was = self.state
                        self._set_state(
                            RUNNING,
                            'capture resumed' if was in (PAUSED, RECONNECTING) else None)
                    except Exception as e:  # noqa: BLE001 -- retried below
                        self._close_source()
                        # Shown to clients, so a fixed text; the detail is logged.
                        self.last_error = f'cannot open {self._port_label()}'
                        logger.info('console %s: open failed: %s', self.name, e)
                        self._set_state(WAITING)
                        self._wake.wait(OPEN_RETRY_S)
                        self._wake.clear()
                        continue

                try:
                    data = self.source.read()
                    if data:
                        self.buffer.feed(data)
                    else:
                        self.buffer.flush_partial()
                except Exception as e:  # noqa: BLE001 -- classified below
                    if self._stop.is_set() or self._paused():
                        # Teardown or a pause closed the port under the read.
                        continue
                    if self.source.is_gone(e):
                        self.buffer.flush_partial(force=True)
                        self._set_state(RECONNECTING, 'device lost; waiting for it to return')
                        healed = self.source.reconnect(
                            lambda: self._stop.is_set() or self._paused())
                        if healed:
                            self._set_state(RUNNING, f'reconnected to {self.source.device_path}')
                            continue
                    self.last_error = f'read failed on {self._port_label()}'
                    logger.warning('console %s: read failed: %s', self.name, e)
                    self._close_source()
                    is_open = False
                    self._set_state(WAITING)
                    self._wake.wait(OPEN_RETRY_S)
                    self._wake.clear()
        finally:
            if is_open:
                self._close_source()
            self._released.set()
            self.buffer.flush_partial(force=True)
            self._set_state(STOPPED)
            self.buffer.close()
            if self._on_stop is not None:
                try:
                    self._on_stop(self)
                except Exception:  # noqa: BLE001
                    logger.exception('console %s: on_stop failed', self.name)
