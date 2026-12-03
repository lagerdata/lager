# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager uart NET --duration N` in JSON output mode.

A read-only session streams the serial data to stdout as it arrives. In JSON
mode the client collects it instead and prints one object when the read ends:
the text, the byte count and what stopped the read. The box's `error` event
becomes the error envelope, with the take-over command for a held net. These
tests drive the client's event handlers directly, with no box.
"""

import json
import re

import pytest

from cli import exit_codes, output
from cli.commands.communication import websocket_client as wsc


def _client(**bounds):
    output.set_mode('json')
    return wsc.UARTWebSocketClient('http://192.0.2.10:9000', 'uart1', {}, interactive=False,
                                   box_label='bench-a', **bounds)


def _envelope(err):
    (line,) = err.strip().splitlines()
    return json.loads(line)['error']


def test_a_read_is_one_object_with_the_serial_text(capsys):
    client = _client(duration=1.0)
    client._on_uart_connected({'device_path': '/dev/ttyUSB0', 'baudrate': 115200})
    client._on_uart_data({'data': b'boot ok\r\nversion 1.2\r\n'.hex()})
    client.stop_reason = 'duration'
    wsc._finish_capture(client, 0)
    out, err = capsys.readouterr()
    assert json.loads(out) == {
        'netname': 'uart1', 'device_path': '/dev/ttyUSB0', 'baudrate': 115200,
        'output': 'boot ok\r\nversion 1.2\r\n', 'bytes': 22, 'stopped_by': 'duration'}
    assert err == ''


def test_a_matched_pattern_is_reported(capsys):
    client = _client(duration=5.0, until=re.compile(r'v[0-9.]+'))
    client._on_uart_connected({'device_path': '/dev/ttyUSB0', 'baudrate': 9600})
    client._on_uart_data({'data': b'v1.2\n'.hex()})
    assert client.stop_reason == 'match'
    wsc._finish_capture(client, client.bounded_exit_code())
    obj = json.loads(capsys.readouterr().out)
    assert obj['matched'] is True and obj['stopped_by'] == 'match'


def test_a_pattern_that_never_appears_is_a_timeout_envelope(capsys):
    client = _client(duration=1.0, until=re.compile(r'READY'))
    client._on_uart_connected({'device_path': '/dev/ttyUSB0', 'baudrate': 9600})
    client._on_uart_data({'data': b'still booting\n'.hex()})
    client.stop_reason = 'duration'
    with pytest.raises(SystemExit) as exc:
        wsc._finish_capture(client, client.bounded_exit_code())
    assert exc.value.code == exit_codes.TIMEOUT
    out, err = capsys.readouterr()
    assert out == ''
    assert 'still booting' in _envelope(err)['cause']


def test_a_held_net_is_an_envelope_with_the_take_over_command(capsys):
    client = _client(duration=1.0)
    client._on_error({'message': "UART net 'uart1' is in use", 'code': 'net_in_use',
                      'held_by': 'uart1'})
    with pytest.raises(SystemExit) as exc:
        wsc._finish_capture(client, 1)
    assert exc.value.code == exit_codes.FAILURE
    out, err = capsys.readouterr()
    assert out == ''
    env = _envelope(err)
    assert env['problem'] == "UART net 'uart1' is in use"
    assert env['fixes'] == ['lager uart uart1 --force --box bench-a']


def test_a_failure_already_shown_is_not_shown_twice(capsys):
    client = _client(duration=1.0)
    client.failure_shown = True
    wsc._finish_capture(client, 1)
    assert capsys.readouterr() == ('', '')


def test_text_mode_streams_as_before(capsys):
    output.set_mode('text')
    client = wsc.UARTWebSocketClient('http://192.0.2.10:9000', 'uart1', {}, interactive=False,
                                     duration=1.0)
    assert client.capture is False
