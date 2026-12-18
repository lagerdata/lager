# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""RTT as a console capture source: ``lager console NET:rtt0``.

A capture named ``<debug net>:rtt<channel>`` reads that RTT up-channel
through the same session object ``DebugNet.rtt()`` hands to scripts and to the
``/rtt`` WebSocket, so control-block detection, the J-Link and OpenOCD
backends, and re-attaching after a flash all behave the same way.

The RTT telnet port takes one client. A capture therefore pauses when
``gdbserver --rtt``, the ``/rtt`` WebSocket or a script's ``dbg.rtt()`` takes
the channel, and resumes when it closes, as a UART capture does for
``lager uart``.

The capture keeps text lines. Firmware that logs in a binary format (defmt)
needs ``gdbserver --rtt | defmt-print`` or ``dbg.rtt_defmt()`` instead.
"""

from __future__ import annotations

import logging
import re
import time

logger = logging.getLogger(__name__)

_NAME_RE = re.compile(r'^(?P<net>.+):rtt(?P<channel>\d{1,3})$')

#: After an attach fails (no control block yet), wait this long before the
#: next attempt. Each attempt can scan target RAM through the debugger, and on
#: a probe in all-stop mode the scan halts the core while it reads, so the
#: capture must not retry at the capture's usual 2 s pace.
ATTACH_RETRY_S = 10.0
#: The session object re-attaches by itself after a gdbserver restart, for up
#: to 30 s. Past this, the capture closes it and opens a new one.
DETACHED_GIVE_UP_S = 35.0


def parse_rtt_name(name: str):
    """``('dbg', 0)`` for ``'dbg:rtt0'``, or None when *name* is not an RTT console."""
    m = _NAME_RE.match(name or '')
    if not m:
        return None
    return m.group('net'), int(m.group('channel'))


def rtt_console_name(net: str, channel: int = 0) -> str:
    """The capture name for RTT *channel* of debug net *net*."""
    return f'{net}:rtt{int(channel)}'


def _strip_jlink_banner(chunk: bytes) -> bytes:
    """Drop J-Link's telnet greeting, which every new RTT connection starts with.

    Same rule as the ``/rtt`` WebSocket and ``/debug/rtt``: three lines that
    start with ``SEGGER`` or say ``terminal output``. OpenOCD sends none.
    """
    if chunk.startswith(b'SEGGER') or b'terminal output' in chunk[:200]:
        lines = chunk.split(b'\r\n')
        if len(lines) >= 3:
            chunk = b'\r\n'.join(lines[3:])
    return b'' if chunk == b'\r\n' else chunk


class RttNotReady(ConnectionError):
    """The RTT channel cannot be read yet (no GDB server, or no control block)."""


class RttSource:
    """The capture's view of an RTT channel: open, read, write, close."""

    kind = 'rtt'
    device_path = None
    line_ending = b'\n'

    def __init__(self, net: str, channel: int, debug_factory, *, clock=time.monotonic):
        self.net = net
        self.channel = channel
        self._debug_factory = debug_factory
        self._clock = clock
        self._dbg = None
        self._session = None
        self._strip_banner = True
        self._banner_pending = False
        self._next_attach = 0.0
        self._attach_error = None
        self._detached_since = None
        self._sock = None

    def describe(self) -> dict:
        return {'kind': self.kind, 'debug_net': self.net, 'channel': self.channel,
                'backend': getattr(self._dbg, 'backend', None)}

    def open(self) -> None:
        now = self._clock()
        if now < self._next_attach:
            # Keep reporting why the last attach failed.
            raise RttNotReady(self._attach_error or 'waiting to attach to RTT')
        dbg = self._debug_factory()
        try:
            running = bool(dbg.status().get('running'))
        except Exception:  # noqa: BLE001 -- an unknown status is "not yet"
            running = False
        if not running:
            # Cheap (a PID check), so this does not set the attach backoff.
            raise RttNotReady(f'no GDB server runs for {self.net}')
        session = dbg.open_rtt_session(channel=self.channel)
        try:
            session.__enter__()
        except Exception:
            self._next_attach = now + ATTACH_RETRY_S
            self._attach_error = f'RTT channel {self.channel} of {self.net} is not ready'
            raise
        self._dbg = dbg
        self._session = session
        self._strip_banner = getattr(dbg, 'backend', None) != 'openocd'
        self._banner_pending = self._strip_banner
        self._detached_since = None
        self._sock = getattr(session, '_socket', None)
        self._release_gdb()

    def read(self) -> bytes:
        session = self._session
        if session is None:
            raise RttNotReady('RTT session is closed')
        data = session.read_some(timeout=0.1)
        sock = getattr(session, '_socket', None)
        if sock is not None and sock is not self._sock:
            # A new telnet connection: the session re-attached after a GDB
            # server restart, and ran the control-block scan through GDB again.
            self._sock = sock
            self._banner_pending = self._strip_banner
            self._release_gdb()
        if data:
            self._detached_since = None
            if self._banner_pending:
                # Only the first data of each telnet connection can be it.
                self._banner_pending = False
                data = _strip_jlink_banner(data)
            return data
        if getattr(session, '_socket', True) is None:
            # Re-attaching after a gdbserver restart. The session gives up
            # after its own deadline and then returns None forever, so give up
            # a little later and let the capture open a fresh one.
            now = self._clock()
            if self._detached_since is None:
                self._detached_since = now
            elif now - self._detached_since > DETACHED_GIVE_UP_S:
                self._detached_since = None
                raise RttNotReady('RTT did not re-attach after the GDB server restarted')
        return b''

    def _release_gdb(self) -> None:
        """Close the GDB client the J-Link control-block scan left open.

        The scan runs through a GDB connection that this process caches, and a
        J-Link GDB server serves one GDB client at a time. The RTT stream
        itself is a telnet port and does not need it, so a long-lived capture
        must not keep the debug service (memrd, flash, the RTT probe) out.
        """
        dbg = self._dbg
        if dbg is None or getattr(dbg, 'backend', None) == 'openocd':
            return
        device = getattr(dbg, 'device', None)
        if not device:
            return
        try:
            from lager.debug.gdb import disconnect_gdb_client
            disconnect_gdb_client(device=device, port=getattr(dbg, 'gdb_port', 2331))
        except Exception:  # noqa: BLE001 -- best effort
            logger.info('console %s:rtt%s: could not release the GDB client',
                        self.net, self.channel, exc_info=True)

    def write(self, data: bytes) -> None:
        if self._session is None:
            raise RttNotReady('RTT session is closed')
        self._session.write(data)

    def close(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            try:
                session.__exit__(None, None, None)
            except Exception:  # noqa: BLE001 -- closing must not raise
                logger.warning('console %s:rtt%s: close failed', self.net, self.channel,
                               exc_info=True)

    def is_gone(self, exc: Exception) -> bool:
        # The session re-attaches by itself; there is no device to wait for.
        return False

    def reconnect(self, stop_check) -> bool:
        return False


def make_rtt_source(name: str):
    """An :class:`RttSource` for capture *name* (``NET:rttN``), or None if not one.

    Raises LookupError when NET is not a saved debug net.
    """
    parsed = parse_rtt_name(name)
    if parsed is None:
        return None
    net, channel = parsed
    from lager.core import get_saved_nets
    record = next((r for r in get_saved_nets()
                   if r.get('role') == 'debug' and r.get('name') == net), None)
    if record is None:
        raise LookupError(f"no debug net named '{net}' on this box")

    def factory():
        from lager.nets.debug_net import make_debug
        return make_debug(net, record)

    return RttSource(net, channel, factory)
