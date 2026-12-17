# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""ConsoleCapture and the registry: the reader thread, pause leases (the
back-compat guarantee for `lager uart` and `UARTNet.connect()`), the write
lease, idle stop and re-enumeration. Driven with a fake port."""

import queue
import threading
import time

import pytest

from lager.console import capture as capture_mod
from lager.console import registry
from lager.console.capture import (
    ConsoleCapture, ConsoleNotRunning, PAUSED, RUNNING, STOPPED, WAITING, WriteInUse,
)


class Gone(Exception):
    pass


class FakePort:
    """Stands in for a UART: one exclusive opener at a time, like the flock."""

    kind = 'uart'

    def __init__(self, device_path='/dev/ttyUSB0'):
        self.device_path = device_path
        self.line_ending = b'\r\n'
        self.incoming = queue.Queue()
        self.written = []
        self.is_open = False
        self.held_elsewhere = False
        self.opens = 0
        self.fail_next_read = None
        self.reconnect_result = True
        self.lock = threading.Lock()

    def describe(self):
        return {'kind': self.kind, 'device_path': self.device_path}

    def open(self):
        with self.lock:
            if self.held_elsewhere or self.is_open:
                raise OSError(11, 'Resource temporarily unavailable (locked)')
            self.is_open = True
            self.opens += 1

    def read(self):
        if self.fail_next_read is not None:
            exc, self.fail_next_read = self.fail_next_read, None
            raise exc
        if not self.is_open:
            raise OSError(9, 'Bad file descriptor')
        try:
            return self.incoming.get(timeout=0.02)
        except queue.Empty:
            return b''

    def write(self, data):
        self.written.append(data)

    def close(self):
        with self.lock:
            self.is_open = False

    def is_gone(self, exc):
        return isinstance(exc, Gone)

    def reconnect(self, stop_check):
        self.close()
        if self.reconnect_result:
            self.device_path = '/dev/ttyUSB1'
            self.is_open = True
            return True
        return False

    # The other side of the flock: what `lager uart` would do.
    def take_exclusively(self):
        with self.lock:
            if self.is_open:
                raise OSError(11, 'Resource temporarily unavailable (locked)')
            self.held_elsewhere = True

    def give_back(self):
        self.held_elsewhere = False


def wait_for(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def port():
    return FakePort()


@pytest.fixture
def cap(port, monkeypatch):
    monkeypatch.setattr(capture_mod, 'OPEN_RETRY_S', 0.05)
    monkeypatch.setattr(capture_mod, 'PID_CHECK_S', 0.05)
    c = ConsoleCapture('uart1', port).start()
    yield c
    c.stop()


def texts(c, since=0):
    return [line.text for line in c.buffer.read(since).lines]


def test_bytes_from_the_port_become_lines(cap, port):
    assert wait_for(lambda: cap.state == RUNNING)
    port.incoming.put(b'hello\nworld\n')
    assert wait_for(lambda: texts(cap) == ['hello', 'world'])


def test_pause_releases_the_port_and_resume_takes_it_back(cap, port):
    assert wait_for(lambda: cap.state == RUNNING)
    assert cap.pause('uart-session:abc', reason='lager uart session') is True
    # What `lager uart` does next: an exclusive open. It must succeed.
    port.take_exclusively()
    assert cap.state == PAUSED or wait_for(lambda: cap.state == PAUSED)
    port.give_back()
    assert cap.resume('uart-session:abc')
    assert wait_for(lambda: cap.state == RUNNING)
    assert port.opens == 2
    notes = [t for t in texts(cap) if t.startswith('[lager]')]
    assert notes == ['[lager] capture paused: lager uart session', '[lager] capture resumed']


def test_a_capture_stays_paused_until_every_lease_is_released(cap, port):
    assert wait_for(lambda: cap.state == RUNNING)
    cap.pause('a')
    cap.pause('b')
    cap.resume('a')
    time.sleep(0.15)
    assert cap.state == PAUSED and not port.is_open
    cap.resume('b')
    assert wait_for(lambda: cap.state == RUNNING)


def test_a_lease_held_for_a_dead_process_is_released(cap, port):
    alive = {'yes': True}
    cap._pid_alive = lambda pid: alive['yes']
    assert wait_for(lambda: cap.state == RUNNING)
    cap.pause('pid:4242:x', pid=4242)
    time.sleep(0.15)
    assert cap.state == PAUSED
    alive['yes'] = False
    assert wait_for(lambda: cap.state == RUNNING)
    assert cap.leases() == []


def test_a_busy_port_is_retried_until_it_is_free(port, monkeypatch):
    monkeypatch.setattr(capture_mod, 'OPEN_RETRY_S', 0.05)
    port.held_elsewhere = True
    c = ConsoleCapture('uart1', port).start()
    try:
        assert wait_for(lambda: c.state == WAITING and c.last_error)
        # A fixed text clients may see; the OSError detail stays in the log.
        assert c.last_error == 'cannot open /dev/ttyUSB0'
        port.give_back()
        assert wait_for(lambda: c.state == RUNNING)
    finally:
        c.stop()


def test_the_write_lease_admits_one_holder(cap, port):
    assert wait_for(lambda: cap.state == RUNNING)
    assert cap.write('agent-a', b'version', newline=True) == len(b'version\r\n')
    assert port.written == [b'version\r\n']
    with pytest.raises(WriteInUse) as exc:
        cap.write('agent-b', b'reboot')
    assert exc.value.held_by == 'agent-a'
    cap.write('agent-a', b'again')            # the holder renews
    assert cap.release_write('agent-a')
    cap.write('agent-b', b'reboot')           # free once released


def test_the_write_lease_expires(cap, monkeypatch):
    assert wait_for(lambda: cap.state == RUNNING)
    monkeypatch.setattr(capture_mod, 'WRITE_LEASE_TTL_S', 0.05)
    cap.write('agent-a', b'x')
    time.sleep(0.1)
    cap.write('agent-b', b'y')
    assert cap.writer() == 'agent-b'


def test_a_paused_console_refuses_writes(cap):
    assert wait_for(lambda: cap.state == RUNNING)
    cap.pause('uart-session:abc')
    assert wait_for(lambda: cap.state == PAUSED)
    with pytest.raises(ConsoleNotRunning):
        cap.write('agent-a', b'x')


def test_reenumeration_heals_in_place(cap, port):
    assert wait_for(lambda: cap.state == RUNNING)
    port.fail_next_read = Gone('device disconnected')
    assert wait_for(lambda: any('reconnected to /dev/ttyUSB1' in t for t in texts(cap)))
    assert cap.state == RUNNING


def test_an_idle_capture_stops_itself_and_leaves_the_registry(port, monkeypatch):
    monkeypatch.setattr(registry, 'source_factory', lambda name: port)
    monkeypatch.setattr(capture_mod, 'IDLE_TIMEOUT_S', 0.1)
    registry._captures.clear()
    c = registry.get_or_start('uart1')
    c.idle_timeout = 0.1
    assert wait_for(lambda: c.state == STOPPED)
    assert registry.get('uart1') is None and not port.is_open


def test_a_persistent_capture_does_not_stop_when_idle(port):
    c = ConsoleCapture('uart1', port, persistent=True, idle_timeout=0.05).start()
    try:
        time.sleep(0.2)
        assert c.alive
    finally:
        c.stop()


class TestRegistry:
    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        monkeypatch.setattr(capture_mod, 'PID_CHECK_S', 0.05)
        registry._captures.clear()
        yield
        registry.stop_all()

    def test_get_or_start_returns_the_running_capture(self, port, monkeypatch):
        calls = []
        monkeypatch.setattr(registry, 'source_factory',
                            lambda name: calls.append(name) or port)
        a = registry.get_or_start('uart1')
        b = registry.get_or_start('uart1')
        assert a is b and calls == ['uart1']

    def test_pause_for_matches_by_device_path_too(self, monkeypatch):
        ports = {'uart1': FakePort('/dev/ttyUSB0'), 'other': FakePort('/dev/ttyUSB9')}
        monkeypatch.setattr(registry, 'source_factory', lambda name: ports[name])
        registry.get_or_start('uart1')
        registry.get_or_start('other')
        assert wait_for(lambda: ports['uart1'].is_open and ports['other'].is_open)
        # A second net name on the same adapter: pausing by device frees it.
        assert registry.pause_for('lease-1', name='uart1-alias',
                                  device_path='/dev/ttyUSB0') == ['uart1']
        assert not ports['uart1'].is_open and ports['other'].is_open
        assert registry.resume('lease-1') == ['uart1']

    def test_pause_for_with_nothing_running_is_a_no_op(self):
        assert registry.pause_for('lease-1', name='uart1') == []
        assert registry.resume('lease-1') == []

    def test_autostart_starts_only_uart_nets_marked_console(self, port, monkeypatch):
        monkeypatch.setattr(registry, 'source_factory', lambda name: port)
        started = registry.autostart([
            {'name': 'uart1', 'role': 'uart', 'console': True},
            {'name': 'uart2', 'role': 'uart'},
            {'name': 'supply1', 'role': 'power-supply', 'console': True},
        ])
        assert started == ['uart1'] and registry.get('uart1').persistent

    def test_autostart_never_raises(self, monkeypatch):
        def boom(name):
            raise FileNotFoundError('adapter unplugged')
        monkeypatch.setattr(registry, 'source_factory', boom)
        assert registry.autostart([{'name': 'u', 'role': 'uart', 'console': True}]) == []
