# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
box/lager/http_handlers/request_body.py -- json_object_body and params_object.

The route tests post only `application/json` bodies that are empty, malformed
or not an object. Two branches had no test that could fail: a body that is
only whitespace means `{}` like an empty one, and a body sent without a JSON
content type is refused as not JSON even when its text parses.

The module is loaded from its file so the test does not import the
`lager.http_handlers` package, whose other handlers need hardware libraries.
"""
import importlib.util
import pathlib
import unittest

from flask import Flask

_PATH = (pathlib.Path(__file__).resolve().parents[3]
         / "box" / "lager" / "http_handlers" / "request_body.py")
_spec = importlib.util.spec_from_file_location("_request_body_under_test", _PATH)
request_body = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(request_body)

_APP = Flask(__name__)


def _parse(data, content_type):
    with _APP.test_request_context(
            "/", method="POST", data=data, content_type=content_type):
        return request_body.json_object_body()


class JsonObjectBodyTests(unittest.TestCase):
    def test_an_empty_body_is_an_empty_object(self):
        for ct in ("application/json", "text/plain"):
            self.assertEqual(_parse("", ct), ({}, None), ct)

    def test_a_whitespace_only_body_is_an_empty_object(self):
        for body in (" ", "\n", " \r\n\t "):
            for ct in ("application/json", "text/plain"):
                self.assertEqual(_parse(body, ct), ({}, None), (body, ct))

    def test_json_text_without_a_json_content_type_is_not_json(self):
        for body in ('{"a": 1}', "null", "[1]", "{bad"):
            self.assertEqual(_parse(body, "text/plain"),
                             (None, request_body.NOT_JSON), body)


if __name__ == "__main__":
    unittest.main()
