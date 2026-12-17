# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""UARTNet gives the port to a script the way it always has: a console
capture of the net (``lager console``) is paused before ``connect()`` or
``get_path()`` hands out the port, and closing the connection resumes it."""

import pytest

from lager.protocols.uart import console_client, uart_bridge, uart_net


class FakeSerial:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeBridge:
    fail = None

    def __init__(self, **kw):
        self.kw = kw
        self.device_path = '/dev/ttyUSB3'
        self.serial_conn = None

    def _connect(self):
        if FakeBridge.fail:
            raise FakeBridge.fail
        self.serial_conn = FakeSerial()


@pytest.fixture
def calls(monkeypatch):
    calls = []
    monkeypatch.setattr(uart_bridge, 'UARTBridge', FakeBridge)
    monkeypatch.setattr(console_client, 'pause_capture',
                        lambda net, **kw: calls.append(('pause', net, kw.get('device_path')))
                        or 'lease-1')
    monkeypatch.setattr(console_client, 'resume_capture',
                        lambda net, lease, **kw: calls.append(('resume', net, lease)))
    FakeBridge.fail = None
    return calls


def _net():
    return uart_net.UARTNet('uart1', {'name': 'uart1', 'pin': 'ABC', 'channel': '0',
                                      'params': {'baudrate': 115200}})


def test_connect_pauses_the_capture_and_close_resumes_it(calls):
    conn = _net().connect()
    assert calls == [('pause', 'uart1', '/dev/ttyUSB3')]
    conn.close()
    assert conn.closed == 1
    assert calls[-1] == ('resume', 'uart1', 'lease-1')


def test_the_context_manager_resumes_too(calls):
    with _net().connect():
        pass
    assert calls[-1] == ('resume', 'uart1', 'lease-1')


def test_a_failed_open_resumes_at_once(calls):
    FakeBridge.fail = OSError(16, 'busy')
    with pytest.raises(OSError):
        _net().connect()
    assert [c[0] for c in calls] == ['pause', 'resume']


def test_get_path_pauses_once_for_the_life_of_the_process(calls):
    net = _net()
    assert net.get_path() == '/dev/ttyUSB3'
    net._device_path = '/dev/ttyUSB3'
    net.get_path()
    assert [c[0] for c in calls] == ['pause']


def test_no_console_service_changes_nothing(monkeypatch):
    monkeypatch.setattr(uart_bridge, 'UARTBridge', FakeBridge)
    FakeBridge.fail = None
    # The real pause_capture against a port nothing listens on: returns None.
    monkeypatch.setattr(console_client, 'DEFAULT_URL', 'http://127.0.0.1:9')
    real = console_client.pause_capture
    monkeypatch.setattr(console_client, 'pause_capture',
                        lambda net, **kw: real(net, base_url='http://127.0.0.1:9', **kw))
    conn = _net().connect()
    conn.close()
    assert conn.closed == 1
