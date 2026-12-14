# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Timeout bounds on BLE ``info`` and BluFi ``scan``.

Every other BLE action range-checks ``timeout`` to 0.1-300 s before handing
it to ``run_bleak``. ``info`` and BluFi ``scan`` did not, so a negative, NaN
or huge timeout reached the bleak loop (a huge one holds the Flask worker and
the adapter lock for that long, or overflows the thread wait), and an
explicit 0 was silently replaced by the default.
"""

from __future__ import annotations

import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _stub(dotted: str) -> None:
    parts = dotted.split(".")
    for i in range(1, len(parts) + 1):
        key = ".".join(parts[:i])
        if key not in sys.modules:
            mod = types.ModuleType(key)
            mod.__getattr__ = lambda attr: MagicMock()  # type: ignore[method-assign]
            sys.modules[key] = mod


for _dep in ("bleak", "flask_socketio"):
    _stub(_dep)

_BOX_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "box")
)
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager.http_handlers import ble as ble_handler  # noqa: E402
from lager.http_handlers import blufi as blufi_handler  # noqa: E402

ADDR = "AA:BB:CC:DD:EE:01"
BAD_TIMEOUTS = (0, -5, 1e9, float("nan"), float("inf"))


class BleInfoTimeoutTest(unittest.TestCase):
    def _info(self, timeout):
        with patch.object(ble_handler, "require_no_ble_session"), \
                patch.object(ble_handler, "run_bleak") as run:
            run.side_effect = lambda coro, t: (coro.close(), {"services": []})[1]
            ble_handler.info({"address": ADDR, "timeout": timeout})
        return run

    def test_out_of_range_timeout_is_refused_before_bleak(self):
        for timeout in BAD_TIMEOUTS:
            with self.subTest(timeout=timeout):
                with patch.object(ble_handler, "require_no_ble_session"), \
                        patch.object(ble_handler, "run_bleak") as run:
                    with self.assertRaises(ValueError):
                        ble_handler.info({"address": ADDR, "timeout": timeout})
                    run.assert_not_called()

    def test_valid_and_default_timeout_still_run(self):
        self.assertEqual(self._info(2.5).call_args[0][1], 22.5)
        self.assertEqual(self._info(None).call_args[0][1], 30.0)


class BlufiScanTimeoutTest(unittest.TestCase):
    def test_out_of_range_timeout_is_refused_before_bleak(self):
        for timeout in BAD_TIMEOUTS:
            with self.subTest(timeout=timeout):
                with patch.object(blufi_handler, "run_bleak") as run:
                    with self.assertRaises(ValueError):
                        blufi_handler._scan({"timeout": timeout})
                    run.assert_not_called()

    def test_http_answers_400(self):
        with patch.object(blufi_handler, "require_no_ble_session"), \
                patch.object(blufi_handler, "run_bleak") as run:
            body, status = blufi_handler.handle_command(
                {"action": "scan", "params": {"timeout": -1}})
        self.assertEqual(status, 400)
        self.assertIn("timeout", body["error"])
        run.assert_not_called()

    def test_default_timeout_still_runs(self):
        with patch.object(blufi_handler, "run_bleak") as run:
            run.side_effect = lambda coro, t: (coro.close(), [])[1]
            blufi_handler._scan({})
        self.assertEqual(run.call_args[0][1], 30.0)


class BleScanTimeoutTest(unittest.TestCase):
    def test_out_of_range_timeout_is_refused_before_bleak(self):
        # scan read `timeout or 5.0`, so an explicit 0 became 5 s.
        for timeout in BAD_TIMEOUTS:
            with self.subTest(timeout=timeout):
                with patch.object(ble_handler, "require_no_ble_session"), \
                        patch.object(ble_handler, "run_bleak") as run:
                    with self.assertRaises(ValueError):
                        ble_handler.scan({"timeout": timeout})
                    run.assert_not_called()


class BlufiConnectTimeoutTest(unittest.TestCase):
    """connect, provision and wifi-scan passed `timeout` (and wifi-scan's
    `scan_timeout`) to the BluFi client with no range check."""

    def test_out_of_range_connect_timeout_is_refused_before_connecting(self):
        for timeout in BAD_TIMEOUTS:
            with self.subTest(timeout=timeout):
                fake = types.ModuleType("lager.blufi")
                fake.BlufiClient = MagicMock()
                with patch.dict(sys.modules, {"lager.blufi": fake}):
                    with self.assertRaises(ValueError):
                        blufi_handler._connect_and_secure(
                            {"device_name": "dut", "timeout": timeout})
                fake.BlufiClient.assert_not_called()

    def test_out_of_range_scan_timeout_is_refused_before_connecting(self):
        for timeout in BAD_TIMEOUTS:
            with self.subTest(timeout=timeout), \
                    patch.object(blufi_handler, "_connect_and_secure") as conn:
                with self.assertRaises(ValueError):
                    blufi_handler._wifi_scan(
                        {"device_name": "dut", "scan_timeout": timeout})
                conn.assert_not_called()


class BleNumericParamTypeTest(unittest.TestCase):
    """A non-number or infinite count is a 400, not a 502 hardware fault."""

    def _status(self, action, params):
        with patch.object(ble_handler, "require_no_ble_session"), \
                patch.object(ble_handler, "run_bleak") as run:
            body, status = ble_handler.handle_command(
                {"action": action, "params": params})
        run.assert_not_called()
        return body, status

    def test_a_non_number_timeout_is_answered_400(self):
        for timeout in ([1], {"s": 1}):
            with self.subTest(timeout=timeout):
                body, status = self._status(
                    "read", {"address": ADDR, "char": "2a00", "timeout": timeout})
                self.assertEqual(status, 400, body)
                self.assertIn("timeout", body["error"])

    def test_a_non_number_or_infinite_max_messages_is_answered_400(self):
        for count in ([1], float("inf")):
            with self.subTest(max_messages=count):
                body, status = self._status(
                    "notify",
                    {"address": ADDR, "char": "2a00", "max_messages": count})
                self.assertEqual(status, 400, body)
                self.assertIn("max_messages", body["error"])


class BleAddressTypeTest(unittest.TestCase):
    def test_a_non_string_address_is_a_value_error(self):
        for address in (123, ["AA"], {"a": 1}):
            with self.subTest(address=address), self.assertRaises(ValueError):
                ble_handler._require_address({"address": address})


if __name__ == "__main__":
    unittest.main()
