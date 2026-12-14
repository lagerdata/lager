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



class MonitorIntervalTests(unittest.TestCase):
    """The supply and battery monitors pass this to threading.Event.wait,
    which raises OverflowError for inf or a huge float -- outside the
    monitor loop's try, so the thread died silently."""

    def test_non_finite_and_huge_values_are_usable_wait_timeouts(self):
        import threading
        for raw in ("inf", float("inf"), "-inf", "nan", float("nan"), 1e300, "1e300"):
            interval = request_body.monitor_interval(raw)
            self.assertTrue(
                request_body.MONITOR_INTERVAL_MIN <= interval
                <= request_body.MONITOR_INTERVAL_MAX, (raw, interval))
            event = threading.Event()
            event.set()
            event.wait(interval)  # must not raise OverflowError

    def test_ordinary_values(self):
        mi = request_body.monitor_interval
        self.assertEqual(mi(None), 1.0)
        self.assertEqual(mi("2"), 2.0)
        self.assertEqual(mi(0.5), 0.5)
        self.assertEqual(mi(0), request_body.MONITOR_INTERVAL_MIN)
        self.assertEqual(mi(-3), request_body.MONITOR_INTERVAL_MIN)
        self.assertEqual(mi("fast"), 1.0)
        self.assertEqual(mi([1]), 1.0)

    def test_monitor_handlers_use_the_helper(self):
        handlers = _PATH.parent
        for name in ("supply.py", "battery.py"):
            src = (handlers / name).read_text()
            self.assertIn("interval = monitor_interval(data.get('interval'))", src, name)


if __name__ == "__main__":
    unittest.main()
