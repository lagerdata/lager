# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""RTT as a console capture (``lager console NET:rtt0``), and what
``DebugNet.rtt()`` does around it.

* ``RttSource`` reads one RTT up-channel through the backend session that
  ``DebugNet.rtt()`` wraps. It waits (cheaply) while no GDB server runs, backs
  off after a failed attach, because each attach can scan target RAM through
  the probe, strips the J-Link telnet greeting of each new connection, and
  closes the GDB client the scan leaves open, so the debug service can still
  use GDB.
* ``DebugNet.rtt()`` pauses a capture of its channel while the session is
  open, as ``UARTNet.connect()`` does for a UART capture, and adds
  ``read_until``.
"""

import sys
import threading
import time
import types

import pytest

from lager.console import capture as capture_mod
from lager.console import registry
from lager.console import rtt_source
from lager.console.capture import PAUSED, RUNNING, ConsoleCapture
from lager.console.rtt_source import (
    ATTACH_RETRY_S, DETACHED_GIVE_UP_S, RttNotReady, RttSource,
    make_rtt_source, parse_rtt_name, rtt_console_name,
)
from lager.nets import debug_net
from lager.protocols.uart import console_client

from .test_console_capture import wait_for

BANNER = (b'SEGGER J-Link V7.94a - Real time terminal output\r\n'
          b'J-Link V9 compiled\r\nProcess: JLinkGDBServerCLExe\r\n')


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeSession:
    """A backend RTT session: chunks to hand out, and a swappable socket."""

    def __init__(self, chunks=(), fail_enter=None):
        self.chunks = list(chunks)
        self.fail_enter = fail_enter
        self._socket = None
        self.entered = 0
        self.exited = 0
        self.written = []
        self.lock = threading.Lock()

    def __enter__(self):
        if self.fail_enter:
            raise self.fail_enter
        self.entered += 1
        self._socket = object()
        return self

    def __exit__(self, *exc):
        self.exited += 1
        self._socket = None
        return False

    def read_some(self, timeout=1.0):
        with self.lock:
            if self.chunks:
                return self.chunks.pop(0)
        time.sleep(min(timeout, 0.01))
        return None

    def write(self, data):
        self.written.append(data)


class FakeDbg:
    def __init__(self, session, running=True, backend='jlink'):
        self.session = session
        self.running = running
        self.backend = backend
        self.device = 'NRF52840_XXAA'
        self.gdb_port = 2331
        self.opened = 0

    def status(self):
        return {'running': self.running}

    def open_rtt_session(self, channel=0):
        self.opened += 1
        return self.session


@pytest.fixture
def released(monkeypatch):
    """Record disconnect_gdb_client calls instead of killing a GDB process."""
    calls = []
    fake = types.ModuleType('lager.debug.gdb')
    fake.disconnect_gdb_client = lambda device=None, host='127.0.0.1', port=2331: (
        calls.append((device, port)) or True)
    monkeypatch.setitem(sys.modules, 'lager.debug.gdb', fake)
    return calls


def _source(dbg, clock=None):
    return RttSource('dbg', 0, lambda: dbg, clock=clock or Clock())


class TestNames:
    def test_round_trip(self):
        assert rtt_console_name('dbg', 2) == 'dbg:rtt2'
        assert parse_rtt_name('dbg:rtt2') == ('dbg', 2)
        assert parse_rtt_name('swd:main:rtt0') == ('swd:main', 0)

    @pytest.mark.parametrize('name', ['uart1', 'dbg:rtt', 'dbg:rttx', ':rtt0', 'dbg:rtt1234'])
    def test_not_rtt(self, name):
        assert parse_rtt_name(name) is None


class TestRttSource:
    def test_no_gdb_server_waits_without_attaching(self, released):
        dbg = FakeDbg(FakeSession(), running=False)
        src = _source(dbg)
        with pytest.raises(RttNotReady, match='no GDB server'):
            src.open()
        assert dbg.opened == 0
        # Cheap, so no backoff: the next try asks again.
        with pytest.raises(RttNotReady, match='no GDB server'):
            src.open()

    def test_a_failed_attach_backs_off_before_the_next_scan(self, released):
        session = FakeSession(fail_enter=OSError('no control block'))
        dbg = FakeDbg(session)
        clock = Clock()
        src = _source(dbg, clock)
        with pytest.raises(OSError):
            src.open()
        assert dbg.opened == 1
        clock.now += ATTACH_RETRY_S - 1
        with pytest.raises(RttNotReady, match='not ready'):
            src.open()
        assert dbg.opened == 1, 'no second RAM scan inside the backoff'
        clock.now += 2
        session.fail_enter = None
        src.open()
        assert dbg.opened == 2 and session.entered == 1

    def test_the_banner_of_each_connection_is_stripped(self, released):
        src = _source(FakeDbg(FakeSession([BANNER + b'boot\r\n', b'SEGGER is a word\r\n'])))
        src.open()
        assert src.read() == b'boot\r\n'
        # Only the first data of a connection can be the greeting.
        assert src.read() == b'SEGGER is a word\r\n'

    def test_a_reattach_strips_again_and_releases_gdb(self, released):
        session = FakeSession([BANNER + b'a\n'])
        src = _source(FakeDbg(session))
        src.open()
        assert released == [('NRF52840_XXAA', 2331)]
        assert src.read() == b'a\n'
        # The session re-attached on its own after a GDB server restart.
        session._socket = object()
        session.chunks.append(BANNER + b'b\n')
        assert src.read() == b'b\n'
        assert released == [('NRF52840_XXAA', 2331)] * 2

    def test_openocd_keeps_its_bytes_and_has_no_gdb_to_release(self, released):
        session = FakeSession([b'SEGGER-like but OpenOCD\r\n\r\n\r\nx'])
        src = _source(FakeDbg(session, backend='openocd'))
        src.open()
        assert src.read() == b'SEGGER-like but OpenOCD\r\n\r\n\r\nx'
        assert released == []

    def test_gives_up_on_a_session_that_never_reattaches(self, released):
        session = FakeSession()
        clock = Clock()
        src = _source(FakeDbg(session), clock)
        src.open()
        session._socket = None
        assert src.read() == b''
        clock.now += DETACHED_GIVE_UP_S + 1
        with pytest.raises(RttNotReady, match='re-attach'):
            src.read()

    def test_write_and_close(self, released):
        session = FakeSession()
        src = _source(FakeDbg(session))
        src.open()
        src.write(b'help\n')
        src.close()
        assert session.written == [b'help\n'] and session.exited == 1
        with pytest.raises(RttNotReady):
            src.read()


class TestCaptureOfRtt:
    def test_lines_arrive_and_a_pause_frees_the_port(self, released, monkeypatch):
        monkeypatch.setattr(capture_mod, 'OPEN_RETRY_S', 0.05)
        session = FakeSession([BANNER + b'boot\nready\n'])
        cap = ConsoleCapture('dbg:rtt0', _source(FakeDbg(session))).start()
        try:
            assert wait_for(lambda: cap.buffer.next_seq >= 2)
            texts = [ln.text for ln in cap.buffer.read(0).lines]
            assert texts == ['boot', 'ready']
            assert cap.pause('L1', reason='gdbserver --rtt')
            assert session.exited == 1, 'the telnet port is free once pause() returns'
            assert wait_for(lambda: cap.state == PAUSED)
            cap.resume('L1')
            assert wait_for(lambda: cap.state == RUNNING and session.entered == 2)
        finally:
            cap.stop()


class TestRegistryFactory:
    @pytest.fixture
    def nets(self, monkeypatch):
        import lager.core
        saved = [{'name': 'dbg', 'role': 'debug', 'channel': 'NRF52840_XXAA',
                  'instrument': 'jlink'},
                 {'name': 'uart1', 'role': 'uart'}]
        monkeypatch.setattr(lager.core, 'get_saved_nets', lambda: saved, raising=False)
        return saved

    def test_an_rtt_name_builds_an_rtt_source(self, nets):
        src = make_rtt_source('dbg:rtt1')
        assert isinstance(src, RttSource) and (src.net, src.channel) == ('dbg', 1)

    def test_a_uart_name_is_not_rtt(self, nets):
        assert make_rtt_source('uart1') is None

    def test_an_unknown_debug_net(self, nets):
        with pytest.raises(LookupError):
            make_rtt_source('nope:rtt0')
        with pytest.raises(registry.UnknownConsole):
            registry._default_source_factory('nope:rtt0')

    def test_a_uart_net_is_not_an_rtt_source(self, nets):
        with pytest.raises(LookupError):
            make_rtt_source('uart1:rtt0')


class Inner:
    """A backend session for RttSession: canned reads, records calls."""

    def __init__(self, chunks=(), fail_enter=None):
        self.chunks = list(chunks)
        self.fail_enter = fail_enter
        self.calls = []

    def __enter__(self):
        self.calls.append('enter')
        if self.fail_enter:
            raise self.fail_enter
        return self

    def __exit__(self, *exc):
        self.calls.append('exit')
        return False

    def read_some(self, timeout=1.0):
        if self.chunks:
            return self.chunks.pop(0)
        time.sleep(min(timeout, 0.01))
        return None

    def write(self, data):
        self.calls.append(('write', data))


@pytest.fixture
def leases(monkeypatch):
    calls = []
    monkeypatch.setattr(console_client, 'pause_capture',
                        lambda net, **kw: calls.append(('pause', net)) or 'lease-9')
    monkeypatch.setattr(console_client, 'resume_capture',
                        lambda net, lease, **kw: calls.append(('resume', net, lease)))
    return calls


class TestRttSession:
    def test_pauses_the_capture_for_the_length_of_the_session(self, leases):
        inner = Inner()
        with debug_net.RttSession(inner, 'dbg:rtt0') as s:
            assert leases == [('pause', 'dbg:rtt0')]
            s.write(b'x')  # the backend's own method
        assert leases[-1] == ('resume', 'dbg:rtt0', 'lease-9')
        assert inner.calls == ['enter', ('write', b'x'), 'exit']

    def test_a_failed_enter_gives_the_capture_back(self, leases):
        with pytest.raises(OSError):
            with debug_net.RttSession(Inner(fail_enter=OSError('no block')), 'dbg:rtt0'):
                pass
        assert leases == [('pause', 'dbg:rtt0'), ('resume', 'dbg:rtt0', 'lease-9')]

    def test_read_until_matches_across_chunks_and_consumes(self, leases):
        inner = Inner([b'boo', b't v1.', b'2\nready\n'])
        with debug_net.RttSession(inner, 'dbg:rtt0') as s:
            m = s.read_until(r'boot v(\d+\.\d+)', timeout=2)
            assert m.group(1) == '1.2'
            # The match is consumed: the next wait starts after it.
            assert s.read_until('ready', timeout=2).group(0) == 'ready'

    def test_read_until_times_out_with_the_text(self, leases):
        inner = Inner([b'partial \xe2\x9c', b'\x93 done\n'])
        with debug_net.RttSession(inner, 'dbg:rtt0') as s:
            with pytest.raises(debug_net.RttTimeout) as info:
                s.read_until('never', timeout=0.2)
        assert isinstance(info.value, TimeoutError)
        assert info.value.text == 'partial \u2713 done\n'


class TestDebugNet:
    def _net(self):
        assert debug_net._debug_available
        return debug_net.make_debug('dbg', {'channel': 'NRF52840_XXAA', 'instrument': 'jlink'})

    def test_rtt_wraps_the_backend_session(self, monkeypatch, leases):
        dbg = self._net()
        inner = Inner()
        seen = {}

        def fake_open(channel=0, **kw):
            seen['channel'] = channel
            return inner

        monkeypatch.setattr(dbg, 'open_rtt_session', fake_open)
        session = dbg.rtt(channel=2)
        assert isinstance(session, debug_net.RttSession)
        with session:
            pass
        assert seen == {'channel': 2}
        assert leases[0] == ('pause', 'dbg:rtt2')

    def test_console_is_the_capture_of_the_channel(self, monkeypatch):
        made = []
        monkeypatch.setattr(console_client, 'Console', lambda net: made.append(net) or net)
        assert self._net().console(1) == 'dbg:rtt1'
        assert made == ['dbg:rtt1']
