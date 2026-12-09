# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The ``timeout`` form field of POST /python (box/lager/python/service.py).

A value that is not an integer used to raise ValueError out of
_handle_python_execute into do_POST's catch-all, so a client typo was answered
500. A negative value was passed on to /usr/bin/timeout, which rejects it, so
the job exited 125 at once. Both are client errors and are answered 400
before any job is started.
"""

import io
import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest


def _make_module(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__getattr__ = lambda attr: MagicMock()  # type: ignore[method-assign]
    return mod


def _stub(dotted: str) -> None:
    parts = dotted.split('.')
    for i in range(1, len(parts) + 1):
        key = '.'.join(parts[:i])
        if key not in sys.modules:
            sys.modules[key] = _make_module(key)


for _dep in [
    'pyvisa', 'pyvisa.constants', 'pyvisa_py',
    'usb', 'usb.util', 'usb.core', 'pigpio',
    'labjack', 'labjack.ljm', 'nidaqmx',
    'phidget22', 'phidget22.Phidget', 'phidget22.Net',
    'bleak', 'picoscope',
    'serial', 'serial.tools', 'serial.tools.list_ports',
    'spidev', 'smbus', 'smbus2', 'RPi', 'RPi.GPIO', 'gpiod',
]:
    _stub(_dep)

_BOX_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box')
)
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager.python.service import PythonServiceHandler


def _make_handler(fields):
    handler = PythonServiceHandler.__new__(PythonServiceHandler)
    handler.path = '/python'
    handler.command = 'POST'
    handler.requestline = 'POST /python HTTP/1.1'
    handler.request_version = 'HTTP/1.1'
    handler.headers = {}
    handler.client_address = ('127.0.0.1', 0)
    handler.rfile = io.BytesIO(b'')
    handler.wfile = io.BytesIO()
    handler._responses = []
    handler.send_json_response = (
        lambda status, data: handler._responses.append((status, data)))
    handler.send_error_response = (
        lambda status, msg: handler._responses.append((status, {'error': msg})))
    handler.parse_multipart = lambda: dict(fields)
    return handler


@pytest.mark.parametrize('raw', [b'abc', b'1.5', b'', b'-1', b'-300'])
def test_bad_timeout_is_400_and_starts_nothing(raw):
    handler = _make_handler({'timeout': raw, 'script': b'print(1)\n'})
    with patch('lager.python.service.PythonExecutor', create=True) as executor:
        handler.do_POST()
    assert len(handler._responses) == 1
    status, body = handler._responses[0]
    assert status == 400
    assert 'timeout must be a non-negative integer' in body['error']
    executor.assert_not_called()
