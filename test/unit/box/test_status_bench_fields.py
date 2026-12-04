# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``/status`` advertises the bench manifest and carries the two new per-net
metadata fields.

A client that keeps a copy of the bench gates its ``GET /bench`` on
``capabilities.benchManifest``; a box predating the route must read as
"older box", not as "no bench". And the per-net metadata that rides along on
``/status`` must include ``dut_connection`` and ``test_hints`` with the same
always-present-empty-when-unset contract as ``purpose``, so last-write-wins
reconciliation can tell "empty" from "predates the field".
"""

import io
import json
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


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


_HARDWARE_STUBS = [
    'pyvisa', 'pyvisa.constants', 'pyvisa_py',
    'usb', 'usb.util', 'usb.core',
    'pigpio', 'labjack', 'labjack.ljm', 'nidaqmx',
    'phidget22', 'phidget22.Phidget', 'phidget22.Net',
    'bleak', 'picoscope',
    'serial', 'serial.tools', 'serial.tools.list_ports',
    'spidev', 'smbus', 'smbus2', 'RPi', 'RPi.GPIO', 'gpiod',
    'flask_socketio',
]
for _dep in _HARDWARE_STUBS:
    _stub(_dep)

_BOX_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box')
)
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager import box_http_server  # noqa: E402


class BenchManifestCapabilityTest(unittest.TestCase):
    def setUp(self):
        self.client = box_http_server.app.test_client()

    def _capabilities(self):
        resp = self.client.get('/status')
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()['capabilities']

    def test_bench_manifest_capability_reflects_registration(self):
        orig = box_http_server._has_bench_manifest
        try:
            box_http_server._has_bench_manifest = True
            self.assertIs(self._capabilities()['benchManifest'], True)
            box_http_server._has_bench_manifest = False
            self.assertIs(self._capabilities()['benchManifest'], False)
        finally:
            box_http_server._has_bench_manifest = orig

    def test_nets_state_enabled_capability_follows_the_nets_routes(self):
        # GET /nets/state is registered with the other nets routes, so the
        # structured ``enabled`` it carries is advertised exactly when they are.
        orig = box_http_server._has_nets
        try:
            box_http_server._has_nets = True
            self.assertIs(self._capabilities()['netsStateEnabled'], True)
            box_http_server._has_nets = False
            self.assertIs(self._capabilities()['netsStateEnabled'], False)
        finally:
            box_http_server._has_nets = orig

    def test_nets_state_stream_capability_follows_the_nets_routes(self):
        orig = box_http_server._has_nets
        try:
            box_http_server._has_nets = True
            self.assertIs(self._capabilities()['netsStateStream'], True)
            box_http_server._has_nets = False
            self.assertIs(self._capabilities()['netsStateStream'], False)
        finally:
            box_http_server._has_nets = orig

    def test_the_route_is_registered_on_the_real_app(self):
        # The handler imports cleanly on a developer host, so the flag is
        # true and /bench is mounted; this guards against the import guard
        # silently swallowing a regression.
        self.assertTrue(box_http_server._has_bench_manifest)
        rules = {r.rule for r in box_http_server.app.url_map.iter_rules()}
        self.assertIn('/bench', rules)


class StatusNetMetadataFieldsTest(unittest.TestCase):
    """The nets block on /status carries every user-metadata field."""

    def setUp(self):
        self.client = box_http_server.app.test_client()

    def _status_with_saved_nets(self, saved_nets):
        real_open = open
        payload = json.dumps(saved_nets)

        def fake_open(path, *args, **kwargs):
            if path == '/etc/lager/saved_nets.json':
                return io.StringIO(payload)
            if str(path).startswith('/etc/lager/'):
                raise FileNotFoundError(path)
            return real_open(path, *args, **kwargs)

        with patch('builtins.open', side_effect=fake_open):
            resp = self.client.get('/status')
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()['nets']

    def test_non_object_entries_do_not_fail_the_health_probe(self):
        # A hand-edited file with a stray null or string in the list must not
        # turn /status into a 500; the well-formed nets still ride along.
        nets = self._status_with_saved_nets([
            None, "uart1", {"name": "psu1", "role": "power-supply"},
        ])
        self.assertEqual([n['name'] for n in nets], ['psu1'])

    def test_object_at_top_level_does_not_fail_the_health_probe(self):
        self.assertEqual(self._status_with_saved_nets({"name": "psu1"}), [])

    def test_a_non_iterable_tags_value_skips_only_that_record(self):
        nets = self._status_with_saved_nets([
            {"name": "uart1", "role": "uart", "tags": 5},
            {"name": "psu1", "role": "power-supply", "tags": ["rail"]},
            {"name": "vbat", "role": "battery", "test_hints": 7},
        ])
        self.assertEqual([n['name'] for n in nets], ['psu1'])
        self.assertEqual(nets[0]['tags'], ['rail'])

    def _status_when_saved_nets_open_raises(self, make_error):
        real_open = open

        class _Unreadable(io.StringIO):
            def read(self, *args, **kwargs):
                raise make_error()

        def fake_open(path, *args, **kwargs):
            if path == '/etc/lager/saved_nets.json':
                return _Unreadable('')
            if str(path).startswith('/etc/lager/'):
                raise FileNotFoundError(path)
            return real_open(path, *args, **kwargs)

        with patch('builtins.open', side_effect=fake_open):
            resp = self.client.get('/status')
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()['nets']

    def test_a_non_utf8_file_does_not_fail_the_health_probe(self):
        # Reading a text-mode file with bytes that are not UTF-8 raises
        # UnicodeDecodeError from read(), before json gets to parse.
        nets = self._status_when_saved_nets_open_raises(
            lambda: UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte'))
        self.assertEqual(nets, [])

    def test_an_unreadable_file_does_not_fail_the_health_probe(self):
        nets = self._status_when_saved_nets_open_raises(
            lambda: PermissionError(13, 'Permission denied'))
        self.assertEqual(nets, [])

    def test_new_fields_ride_along_and_are_present_when_unset(self):
        nets = self._status_with_saved_nets([
            {"name": "uart1", "role": "uart", "purpose": "console",
             "dut_connection": "J3 pin 4", "test_hints": ["hold nRST"]},
            {"name": "psu1", "role": "power-supply"},
        ])
        by_name = {n['name']: n for n in nets}
        self.assertEqual(by_name['uart1']['dut_connection'], 'J3 pin 4')
        self.assertEqual(by_name['uart1']['test_hints'], ['hold nRST'])
        self.assertEqual(by_name['psu1']['dut_connection'], '')
        self.assertEqual(by_name['psu1']['test_hints'], [])
        # The existing contract for the older fields is unchanged.
        self.assertEqual(by_name['psu1']['purpose'], '')
        self.assertEqual(by_name['psu1']['tags'], [])
