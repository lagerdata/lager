# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The ``runner`` form field of POST /python (box/lager/python/service.py).

``runner=pytest`` is how ``lager python --pytest`` asks the box to run pytest
over the upload. An unknown runner is refused with 400 before anything runs:
running the upload the old way instead would report a test suite that never
ran as a script that passed. A request without the field is unchanged.
"""

import io
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_BOX_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box'))
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager.python.service import PythonServiceHandler  # noqa: E402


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
    handler.send_streaming_response = lambda gen: handler._responses.append((200, 'stream'))
    handler.parse_multipart = lambda: dict(fields)
    return handler


@pytest.mark.parametrize('raw', [b'unittest', b'PYTEST', b'pytest '])
def test_an_unknown_runner_is_400_and_starts_nothing(raw):
    handler = _make_handler({'runner': raw, 'script': b'print(1)\n'})
    with patch('lager.python.service.PythonExecutor', create=True) as executor:
        handler.do_POST()
    status, body = handler._responses[0]
    assert status == 400 and 'runner must be one of pytest' in body['error']
    executor.assert_not_called()


@pytest.mark.parametrize('fields, expected', [
    ({'runner': b'pytest'}, 'pytest'),
    ({}, None),
    ({'runner': b''}, None),
])
def test_the_runner_reaches_the_executor_and_the_record(fields, expected):
    handler = _make_handler({'script': b'def test_x(): pass\n', **fields})
    record = MagicMock()
    record.RunRecorder.begin.return_value = None
    record.prepare_output_dir.return_value = {}
    with patch('lager.python.service.PythonExecutor') as executor, \
            patch('lager.python.service.run_record', record):
        handler.do_POST()
    assert handler._responses == [(200, 'stream')]
    assert executor.return_value.execute.call_args.kwargs['runner'] == expected
    assert record.RunRecorder.begin.call_args.kwargs['runner'] == expected
