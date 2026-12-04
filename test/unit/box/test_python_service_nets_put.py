# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the PUT /nets/<name> handler in box/lager/python/service.py.

That handler saves a whole net record, as the Flask PUT /nets/<name> does,
so it refuses an FTDI gpio net on an ACBUS pin (AC0-AC7) with the same
check. The GPIO driver can drive AD0-AD7 only, so such a net would save and
then fail at first use.

The saved-nets file is mocked; nothing is written to /etc/lager.
"""

import io
import json
import os
import sys
import unittest
from unittest.mock import mock_open, patch

# Reuse the hardware stubs and response capture of the GET /nets/list tests.
sys.path.insert(0, os.path.dirname(__file__))
from test_python_service_nets_list import (  # noqa: E402
    _make_handler,
    _parse_response,
)

FT232H = "USB0::0x0403::0x6014::FT1::INSTR"


def _put(record, name=None):
    """Run do_PUT for *record*; return (status, body, written nets or None)."""
    name = name or record["name"]
    handler = _make_handler(f"/nets/{name}")
    body = json.dumps(record).encode()
    handler.headers = {"Content-Length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    m = mock_open(read_data="[]")
    with patch("builtins.open", m), patch("os.replace") as replace:
        handler.do_PUT()
    status, result = _parse_response(handler)
    written = None
    if replace.called:
        written = json.loads(
            "".join(c.args[0] for c in m().write.call_args_list))
    return status, result, written


def _gpio(pin, **fields):
    rec = {"name": "NET", "role": "gpio", "instrument": "FTDI_FT232H",
           "address": FT232H, "pin": pin}
    rec.update(fields)
    return rec


class TestNetsPutFtdiAcbus(unittest.TestCase):

    def test_acbus_pins_are_refused_with_the_driver_message(self):
        from lager.io.gpio.ft232h_gpio import FT232HGPIO
        for pin in ("AC2", "ac2", 10, "10"):
            status, body, written = _put(_gpio(pin))
            self.assertEqual(status, 400, pin)
            self.assertIsNone(written, pin)
            self.assertIn("AC2 (bit 10)", body["error"])
            with self.assertRaises(Exception) as ctx:
                FT232HGPIO("NET", pin)
            self.assertIn(body["error"], str(ctx.exception))

    def test_ft2232h_acbus_is_refused_too(self):
        status, _, written = _put(_gpio(
            "AC0", instrument="FTDI_FT2232H",
            address="USB0::0x0403::0x6010::FT2::INSTR"))
        self.assertEqual(status, 400)
        self.assertIsNone(written)

    def test_adbus_pins_and_other_records_still_save(self):
        for rec in (
            _gpio(4), _gpio("7"), _gpio("AD5"),
            _gpio(10, role="spi"),           # not a gpio net
            _gpio(10, instrument="LabJack_T7",
                  address="TCPIP::192.0.2.10::INSTR"),  # not FTDI
            _gpio("ZZ9"),                    # unparseable: driver's error
        ):
            status, body, written = _put(rec)
            self.assertEqual(status, 200, (rec, body))
            self.assertEqual([n["name"] for n in written], ["NET"])


if __name__ == "__main__":
    unittest.main()
