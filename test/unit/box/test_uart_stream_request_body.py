# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
box/lager/protocols/uart/views.py -- POST /uart/net/stream request body.

handle_uart_stream read `request.json` and called `.get` on it, so a body that
was malformed JSON, a JSON list or string, or `null`, and an `overrides` value
that was not an object, all ended in its catch-all and were answered 500
"Internal error". They are client errors and are answered 400 now. An object
body still reaches stream_uart_net with its netname and overrides.
"""
import unittest
from unittest import mock

from flask import Flask, request
from lager.protocols.uart import views

_APP = Flask(__name__)


def _post(data, content_type="application/json"):
    with _APP.test_request_context(
            "/uart/net/stream", method="POST", data=data,
            content_type=content_type):
        with mock.patch.object(views, "stream_uart_net",
                               return_value="streamed") as stream:
            result = views.handle_uart_stream(request)
        if isinstance(result, tuple):
            resp, status = result
            return status, resp.get_json(), stream
        return 200, result, stream


class UartStreamBodyTests(unittest.TestCase):
    def test_a_body_that_is_not_an_object_is_400(self):
        for body in ("[1, 2]", '"uart1"', "5", "null"):
            status, payload, stream = _post(body)
            self.assertEqual(status, 400, body)
            self.assertEqual(payload["error"],
                             "Request body must be a JSON object", body)
            stream.assert_not_called()

    def test_malformed_json_is_400(self):
        status, payload, stream = _post("{not json")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "Request body is not valid JSON")
        stream.assert_not_called()

    def test_overrides_that_are_not_an_object_are_400(self):
        for overrides in ("[1]", '"fast"', "115200"):
            body = f'{{"netname": "uart1", "overrides": {overrides}}}'
            status, payload, stream = _post(body)
            self.assertEqual(status, 400, overrides)
            self.assertEqual(payload["error"],
                             "overrides must be a JSON object", overrides)
            stream.assert_not_called()

    def test_an_object_body_reaches_the_stream(self):
        status, result, stream = _post(
            '{"netname": "uart1", "overrides": {"baudrate": 9600}}')
        self.assertEqual((status, result), (200, "streamed"))
        stream.assert_called_once_with("uart1", {"baudrate": 9600}, False)

    def test_null_or_missing_overrides_mean_none(self):
        for body in ('{"netname": "uart1"}',
                     '{"netname": "uart1", "overrides": null}'):
            status, result, stream = _post(body)
            self.assertEqual((status, result), (200, "streamed"), body)
            stream.assert_called_once_with("uart1", {}, False)

    def test_a_missing_netname_is_still_400(self):
        status, payload, stream = _post("{}")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "netname is required")
        stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
