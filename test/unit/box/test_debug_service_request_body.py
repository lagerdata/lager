# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for how the box debug service's `do_POST` reads a request body.

A body the client got wrong is a 400, not a 500, and never a hang:

- a `Content-Length` that is not an integer used to escape `do_POST`'s JSON
  handler as a `ValueError` and come back as a 500;
- a negative `Content-Length` was handed to `rfile.read()`, which reads until
  the client closes the connection, so the request hung;
- a body that is not UTF-8 raised `UnicodeDecodeError`, also a 500;
- a JSON body that is not an object (`[]`, `"x"`, `3`) reached handlers that
  call `data.get(...)` and failed there with an `AttributeError` 500.

service.py pulls in the hardware driver stack transitively, so the same
module stubs the rest of test/unit/box/ uses are installed here too --
`setdefault`, never a meta_path hook.
"""

import io
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _make_module(name):
    mod = types.ModuleType(name)
    mod.__getattr__ = lambda attr: MagicMock()  # type: ignore[method-assign]
    mod.__path__ = []
    return mod


def _stub(dotted):
    parts = dotted.split('.')
    for i in range(1, len(parts) + 1):
        key = '.'.join(parts[:i])
        if key not in sys.modules:
            sys.modules[key] = _make_module(key)


for _dep in ['pyvisa', 'pyvisa.constants', 'usb', 'usb.util', 'usb.core', 'pigpio',
             'labjack', 'labjack.ljm', 'nidaqmx', 'bleak', 'serial',
             'serial.tools', 'serial.tools.list_ports',
             'pygdbmi', 'pygdbmi.gdbcontroller', 'pygdbmi.constants']:
    _stub(_dep)

sys.path.insert(0, os.path.normpath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box')))

from lager.debug import service  # noqa: E402


class _NoEofReader(io.BytesIO):
    """An rfile whose read-to-EOF would block on a live socket.

    A real keep-alive client never closes its end while waiting for the
    reply, so `read(-1)` there waits forever. Fail loudly instead.
    """

    def read(self, size=-1):
        if size is None or size < 0:
            raise AssertionError('rfile.read() called without a length: would hang')
        return super().read(size)


def _post(path, body, content_length=None):
    handler = service.DebugServiceHandler.__new__(service.DebugServiceHandler)
    handler.path = path
    if content_length is None:
        content_length = str(len(body))
    handler.headers = {'Content-Length': content_length}
    handler.rfile = _NoEofReader(body)
    sent = {}

    def send_json_response(code, data):
        sent['status'] = code
        sent['payload'] = data

    handler.send_json_response = send_json_response
    handler.send_error_response = lambda code, message: send_json_response(
        code, {'error': message, 'status': 'error'})
    handler.do_POST()
    return sent['status'], sent['payload']


class DebugServiceRequestBodyTests(unittest.TestCase):

    def test_non_integer_content_length_is_400(self):
        status, payload = _post('/debug/info', b'{}', content_length='abc')
        self.assertEqual(status, 400)
        self.assertIn('Content-Length', payload['error'])

    def test_negative_content_length_is_400_without_reading(self):
        status, payload = _post('/debug/info', b'{}', content_length='-1')
        self.assertEqual(status, 400)
        self.assertIn('Content-Length', payload['error'])

    def test_non_utf8_body_is_400(self):
        status, _payload = _post('/debug/info', b'\xff\xfe{}')
        self.assertEqual(status, 400)

    def test_non_object_json_is_400(self):
        for body in (b'[]', b'"net"', b'3', b'null'):
            with self.subTest(body=body):
                status, payload = _post('/debug/info', body)
                self.assertEqual(status, 400)
                self.assertIn('JSON object', payload['error'])

    def test_non_object_json_on_a_probe_route_never_takes_the_lock(self):
        with patch.object(service, 'probe_lock') as lock:
            status, _payload = _post('/debug/reset', b'[1, 2]')
        self.assertEqual(status, 400)
        lock.assert_not_called()

    def test_empty_body_is_still_400(self):
        status, payload = _post('/debug/info', b'', content_length='0')
        self.assertEqual(status, 400)
        self.assertEqual(payload['error'], 'Empty request body')

    def test_invalid_json_is_still_400(self):
        status, payload = _post('/debug/info', b'{not json')
        self.assertEqual(status, 400)
        self.assertIn('Invalid JSON', payload['error'])

    def test_object_body_reaches_the_handler(self):
        with patch.object(service.DebugServiceHandler, 'handle_info') as info:
            handler = service.DebugServiceHandler.__new__(service.DebugServiceHandler)
            handler.path = '/debug/info'
            handler.headers = {'Content-Length': '2'}
            handler.rfile = _NoEofReader(b'{}')
            handler.send_error_response = MagicMock()
            handler.do_POST()
        info.assert_called_once_with({})
        handler.send_error_response.assert_not_called()


if __name__ == '__main__':
    unittest.main()
