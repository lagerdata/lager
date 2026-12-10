# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
``OutputHandler`` decodes the output channel (fileno 3) of a ``lager python``
stream: the objects a script sends with ``lager.output()``.

The box reads that channel 1024 bytes at a time
(``box/lager/exec/process.py``, ``_drain_file_to_queue``), so an encoded
object larger than about 1 KB reaches the CLI over several frames. With the
encoder and length parsed but only part of the body buffered, ``parse()``
looped forever without yielding, and ``lager python`` hung at full CPU.
"""

import json
import signal
import unittest

from cli.core.utils import OutputHandler, StreamDatatypes, stream_python_output


def _frame(encoder, payload):
    return b'%d %d ' % (encoder, len(payload)) + payload


class _Alarm:
    """Fail the test instead of hanging when parse() spins."""

    def __enter__(self):
        def _timeout(_signum, _frame):
            raise AssertionError('OutputHandler.parse() did not return')
        self._previous = signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(5)
        return self

    def __exit__(self, *exc):
        signal.alarm(0)
        signal.signal(signal.SIGALRM, self._previous)
        return False


class OutputHandlerSplitBodyTests(unittest.TestCase):

    def test_body_split_across_chunks(self):
        obj = list(range(500))
        message = _frame(3, json.dumps(obj).encode())
        self.assertGreater(len(message), 1024)
        handler = OutputHandler()
        out = []
        with _Alarm():
            for i in range(0, len(message), 1024):
                out.extend(handler.receive(message[i:i + 1024]))
        self.assertEqual(out, [(StreamDatatypes.OUTPUT, obj)])

    def test_partial_body_yields_nothing_yet(self):
        handler = OutputHandler()
        with _Alarm():
            self.assertEqual(list(handler.receive(b'1 10 abc')), [])
            self.assertEqual(list(handler.receive(b'defghij')),
                             [(StreamDatatypes.OUTPUT, b'abcdefghij')])

    def test_header_split_across_chunks(self):
        handler = OutputHandler()
        with _Alarm():
            self.assertEqual(list(handler.receive(b'1 1')), [])
            self.assertEqual(list(handler.receive(b'0 0123')), [])
            self.assertEqual(list(handler.receive(b'456789')),
                             [(StreamDatatypes.OUTPUT, b'0123456789')])

    def test_two_objects_in_one_chunk(self):
        handler = OutputHandler()
        with _Alarm():
            out = list(handler.receive(_frame(1, b'ab') + _frame(3, b'[1]')))
        self.assertEqual(out, [(StreamDatatypes.OUTPUT, b'ab'),
                               (StreamDatatypes.OUTPUT, [1])])


class _FakeResponse:
    def __init__(self, body):
        self.headers = {'Lager-Output-Version': '1'}
        self._body = body

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]


def _wire(fileno, chunk):
    return b'%d %d ' % (fileno, len(chunk)) + chunk


class StreamPythonOutputLargeObjectTests(unittest.TestCase):

    def test_large_output_object_over_two_frames(self):
        obj = {'samples': list(range(400))}
        message = _frame(3, json.dumps(obj).encode())
        body = b''.join(_wire(3, message[i:i + 1024])
                        for i in range(0, len(message), 1024))
        body += b'- 1 0'
        with _Alarm():
            items = list(stream_python_output(_FakeResponse(body)))
        self.assertEqual(items, [(StreamDatatypes.OUTPUT, obj),
                                 (StreamDatatypes.EXIT, 0)])


if __name__ == '__main__':
    unittest.main()
