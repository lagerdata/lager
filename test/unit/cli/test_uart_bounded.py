# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Bounded UART reads: `lager uart NET --duration/--until/--max-bytes/--send`.

A plain `lager uart NET` reads until Ctrl+C, so a script or an AI agent that
ran it never got its prompt back. A bounded read ends on its own:

* `--until REGEX` exits 0 once the received text matches (across chunks),
* `--duration S` exits 0 when time runs out -- or 5 (timeout) when an
  `--until` pattern never appeared,
* `--max-bytes N` exits 0 after printing N bytes, and prints no more,
* `--send TEXT` writes one line first, so a command and its reply are one
  non-interactive call,
* the box ending the session first is a failure (1), not a quiet success.

The socket is faked at the socket.io client, so no box is touched.
"""

from __future__ import annotations

import importlib
import io
import re
import types
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from cli import exit_codes

wsc = importlib.import_module('cli.commands.communication.websocket_client')
uart_cmd = importlib.import_module('cli.commands.communication.uart')


def _live_wsc():
    # _connect_uart_http imports the client lazily; patch the live module.
    return importlib.import_module('cli.commands.communication.websocket_client')


class ScriptedSio:
    """A socket.io client whose box replays `chunks`, one per sleep() call.

    ``clock`` is advanced by each sleep so --duration runs on fake time.
    A chunk of None makes the box drop the connection.
    """

    def __init__(self, client, chunks, clock):
        self.client = client
        self.chunks = list(chunks)
        self.clock = clock
        self.written = []

    def connect(self, *a, **k):
        self.client._on_connect()

    def emit(self, event, data=None, namespace=None):
        if event == 'start_uart':
            self.client._on_uart_connected({'device_path': '/dev/ttyUSB0', 'baudrate': 115200})
        elif event == 'uart_write':
            self.written.append(bytes.fromhex(data['data']))

    def sleep(self, seconds):
        self.clock[0] += seconds
        if self.client.uart_active and self.chunks:
            chunk = self.chunks.pop(0)
            if chunk is None:
                self.client._on_disconnect()
            elif chunk:
                self.client._on_uart_data({'data': chunk.hex()})

    def disconnect(self):
        pass


def _run(chunks, **bounds):
    """Run a read-only session; return (exit_code, stdout bytes, bytes sent)."""
    clock = [0.0]
    client = wsc.UARTWebSocketClient('http://box:9000', 'uart1', {'line_ending': 'lf'},
                                     interactive=False, **bounds)
    client.sio = ScriptedSio(client, chunks, clock)
    out = types.SimpleNamespace(buffer=io.BytesIO())
    err = types.SimpleNamespace(buffer=io.BytesIO(), write=lambda s: None, flush=lambda: None)
    with patch('sys.stdout', new=out), patch('sys.stderr', new=err), \
            patch('cli.gateway_auth.auth_headers_for_url', lambda url: {}), \
            patch.object(wsc.time, 'monotonic', lambda: clock[0]), \
            patch.object(wsc, 'disconnect_bounded', lambda sio, timeout=None: None):
        code = client.connect_and_run()
    return code, out.buffer.getvalue(), client.sio.written


# ---------- --until ----------

def test_until_stops_on_a_match():
    code, out, _ = _run([b'booting\n', b'ready> \n', b'never shown\n'],
                        until=re.compile(r'ready>'))
    assert code == exit_codes.OK
    assert out == b'booting\nready> \n'


def test_until_matches_across_chunks():
    code, out, _ = _run([b'firmware v1.', b'2.3\n', b'later\n'],
                        until=re.compile(r'v\d+\.\d+\.\d+'))
    assert code == exit_codes.OK
    assert b'later' not in out


def test_until_without_a_match_in_time_is_a_timeout():
    code, out, _ = _run([b'noise\n'] * 100, until=re.compile('READY'), duration=1.0)
    assert code == exit_codes.TIMEOUT
    assert out.startswith(b'noise\n')


# ---------- --duration / --max-bytes ----------

def test_duration_alone_ends_cleanly():
    code, out, _ = _run([b'tick\n'] * 1000, duration=0.5)
    assert code == exit_codes.OK
    assert 0 < out.count(b'tick') < 1000


def test_max_bytes_truncates_and_stops():
    code, out, _ = _run([b'0123456789', b'abcdef'], max_bytes=12)
    assert code == exit_codes.OK
    assert out == b'0123456789ab'


# ---------- --send ----------

def test_send_writes_the_line_then_reads_the_reply():
    code, out, sent = _run([b'version\n', b'v2.0.1\n'], send='version',
                           until=re.compile(r'v\d'))
    assert sent == [b'version\n']
    assert code == exit_codes.OK
    assert b'v2.0.1' in out


# ---------- the box ends the session ----------

def test_box_disconnect_before_a_bound_is_a_failure():
    code, _, _ = _run([b'partial\n', None], until=re.compile('READY'), duration=10.0)
    assert code == exit_codes.FAILURE


def test_unbounded_read_is_unchanged():
    # No bound: ends only when the box goes away, and that still exits 0.
    code, out, _ = _run([b'a\n', None])
    assert code == 0
    assert out == b'a\n'


# ---------- CLI validation and wiring ----------

@pytest.mark.parametrize('argv, message', [
    (['uart1', '-i', '--duration', '5'], 'cannot be used with --interactive'),
    (['uart1', '--send', 'x'], '--send needs'),
    (['uart1', '--until', '([', '--duration', '1'], 'not a valid regular expression'),
])
def test_invalid_combinations_are_usage_errors(argv, message):
    result = CliRunner().invoke(uart_cmd.uart, argv, obj=MagicMock())
    assert result.exit_code == exit_codes.USAGE
    assert message in result.output


def test_bounds_reach_the_read_only_client(monkeypatch):
    seen = {}

    def fake_readonly(box_url, netname, overrides, box_label=None, **bounds):
        seen.update(bounds)
        return exit_codes.TIMEOUT

    monkeypatch.setattr(_live_wsc(), 'connect_uart_readonly', fake_readonly)
    ctx = MagicMock()
    pattern = re.compile('x')
    uart_cmd._connect_uart_http(ctx, '1.2.3.4', 'uart1', {}, False,
                                bounds={'duration': 2.0, 'until': pattern,
                                        'max_bytes': None, 'send': 'hi'})
    assert seen == {'duration': 2.0, 'until': pattern, 'send': 'hi'}
    ctx.exit.assert_called_once_with(exit_codes.TIMEOUT)


@pytest.mark.parametrize('message, code', [
    ('Connection refused', 4),
    ('Read timed out', 5),
    ('No route to host', 4),
    ('Name or service not known', 4),
    ('something else broke', 1),
])
def test_a_failed_connect_exits_with_its_documented_code(monkeypatch, message, code):
    """An unreachable box exits 4 and a timeout 5, as for other commands.

    These branches run when the connect itself raises out of the session
    (the session normally reports its own connection failure); they used to
    print their error and return without an exit code.
    """
    def fake_readonly(box_url, netname, overrides, box_label=None, **bounds):
        raise OSError(message)

    monkeypatch.setattr(_live_wsc(), 'connect_uart_readonly', fake_readonly)
    monkeypatch.setattr('time.sleep', lambda s: None)
    ctx = MagicMock()
    uart_cmd._connect_uart_http(ctx, '1.2.3.4', 'uart1', {}, False)
    ctx.exit.assert_called_once_with(code)


# ---------------------------------------------------------------------------
# A missing UART net exits 3
# ---------------------------------------------------------------------------

@pytest.fixture
def uart_nets(fake_box, monkeypatch):
    """`lager uart` lists nets from /uart/nets/list, which wraps them."""
    real_get = fake_box.get

    def get(url, **kwargs):
        if url.endswith('/uart/nets/list'):
            fake_box.gets.append(url)
            return fake_box._resp({'nets': [n for n in fake_box.nets if n['role'] == 'uart']})
        return real_get(url, **kwargs)
    monkeypatch.setattr('requests.get', get)
    return fake_box


@pytest.mark.parametrize('argv', [
    ['uart', 'nosuch', '--duration', '2'],
    ['uart', 'nosuch', 'serial-port'],
])
def test_a_missing_net_is_not_found(lager, uart_nets, argv):
    import json
    uart_nets.net('UART0', 'uart')
    result = lager('--output', 'json', *argv, '--box', 'bench-a')
    assert result.exit_code == exit_codes.NOT_FOUND, result.output
    assert result.stdout == ''
    error = json.loads(result.stderr)['error']
    assert error['code'] == 'not_found'
    assert error['cause'] == 'Available uart nets: UART0'


def test_a_missing_net_in_text_mode(lager, uart_nets):
    result = lager('uart', 'nosuch', '--box', 'bench-a', '--duration', '2')
    assert result.exit_code == exit_codes.NOT_FOUND
    assert "UART net 'nosuch' not found" in result.stderr
    assert 'lager nets add nosuch uart' in result.stderr


@pytest.mark.parametrize('exc, code', [
    (ConnectionRefusedError('[Errno 61] Connection refused'), 4),
    (TimeoutError('timed out'), 5),
])
def test_a_refused_or_timed_out_session_returns_its_documented_code(monkeypatch, exc, code):
    """connect_and_run reports a failed connect itself; it used to return 1
    whatever the failure, where other commands exit 4 or 5."""
    wsc = _live_wsc()
    gateway_auth = importlib.import_module('cli.gateway_auth')
    monkeypatch.setattr(gateway_auth, 'ws_handshake_recovery',
                        lambda url, headers=None: ({}, None))
    monkeypatch.setattr(wsc.sys.stdin, 'isatty', lambda: False, raising=False)
    client = wsc.UARTWebSocketClient('http://10.0.0.5:9000', 'uart1', {},
                                     interactive=False)
    client.sio = MagicMock()
    client.sio.connect.side_effect = exc
    assert client.connect_and_run() == code
    assert client.failure_shown
