# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Request-body checks on the python-exec service (box/lager/python/service.py).

POST /binaries/remove, /python/kill and /python/attach decode a JSON body.
A body that is malformed, not UTF-8, or not a JSON object is a 400 with the
same messages the port-9000 routes use, never a 500 from an uncaught
exception. The box package pulls hardware-only deps via lager/__init__.py,
so they are stubbed in sys.modules before importing (as in
test_python_service_breakpoint).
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

from lager.python import service as service_mod  # noqa: E402
from lager.python.service import PythonServiceHandler  # noqa: E402

NOT_JSON = 'Request body is not valid JSON'
NOT_OBJECT = 'Request body must be a JSON object'


def _make_handler(raw: bytes):
    handler = PythonServiceHandler.__new__(PythonServiceHandler)
    handler.headers = {'Content-Length': str(len(raw))}
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler._responses = []
    handler.send_json_response = (
        lambda status, data: handler._responses.append((status, data)))
    handler.send_error_response = (
        lambda status, msg: handler._responses.append((status, {'error': msg})))
    return handler


BAD_BODIES = [
    (b'{bad', NOT_JSON),
    (b'\xff\xfe{}', NOT_JSON),          # not UTF-8: UnicodeDecodeError
    (b'null', NOT_OBJECT),
    (b'["tool"]', NOT_OBJECT),
    (b'"tool"', NOT_OBJECT),
    (b'42', NOT_OBJECT),
]


@pytest.mark.parametrize('raw,message', BAD_BODIES)
def test_binaries_remove_bad_body_is_400(raw, message):
    h = _make_handler(raw)
    with patch.object(service_mod.binaries_store, 'remove_binary') as remove:
        h._handle_binaries_remove()
    assert h._responses == [(400, {'error': message})]
    remove.assert_not_called()


@pytest.mark.parametrize('name', [123, ['x'], {'a': 1}])
def test_binaries_remove_non_string_name_is_400(name):
    import json
    h = _make_handler(json.dumps({'name': name}).encode())
    h._handle_binaries_remove()
    assert h._responses == [(400, {'error': 'name must be a string'})]


@pytest.mark.parametrize('raw,message', BAD_BODIES + [(b'', NOT_JSON)])
def test_python_kill_bad_body_is_400_and_kills_nothing(raw, message):
    # An empty body is refused too: read as {}, it would mean "kill every
    # process".
    h = _make_handler(raw)
    with patch.object(service_mod.PythonExecutor, 'kill_process') as kill:
        h._handle_python_kill()
    assert h._responses == [(400, {'error': message})]
    kill.assert_not_called()


@pytest.mark.parametrize('raw,message', BAD_BODIES)
def test_python_attach_bad_body_is_400(raw, message):
    h = _make_handler(raw)
    h._handle_python_attach()
    assert h._responses == [(400, {'error': message})]


class _NoReadPastEnd(io.BytesIO):
    """A request stream that fails the test if read to EOF: a negative
    Content-Length made the handler call rfile.read(-1), which on a real
    socket waits until the client closes the connection."""

    def read(self, size=-1):
        assert size is not None and size >= 0, 'read to EOF'
        return super().read(size)


@pytest.mark.parametrize('length', ['-1', 'abc', '1.5'])
def test_a_bad_content_length_is_400_without_reading(length):
    h = _make_handler(b'{}')
    h.headers = {'Content-Length': length}
    h.rfile = _NoReadPastEnd(b'{}')
    with patch.object(service_mod.binaries_store, 'remove_binary') as remove:
        h._handle_binaries_remove()
    assert h._responses == [(400, {'error': NOT_JSON})]
    remove.assert_not_called()


@pytest.mark.parametrize('raw,message', BAD_BODIES + [(b'', NOT_JSON)])
def test_put_nets_bad_body_is_400(raw, message):
    # PUT /nets/<name> parsed the body with json.loads and called .get() on
    # it, so these were a 500.
    h = _make_handler(raw)
    h.path = '/nets/n1'
    h.do_PUT()
    assert h._responses == [(400, {'error': message})]
