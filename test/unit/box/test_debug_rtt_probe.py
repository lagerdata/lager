# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`/debug/rtt/probe`, and the console-capture pause around `/debug/rtt`.

`gdbserver --rtt-reset` used to sleep a fixed 3.5 s after the reset and hope
the firmware had set up its RTT control block. It now polls the probe
endpoint, which answers ``found`` from one scan of the search range. The
endpoint must:

* answer 200 with ``found: false`` (not an error) while there is no GDB server
  or no control block, so the CLI keeps polling;
* run under the probe lock, so a scan never reads RAM through the probe while
  a flash holds it;
* never put exception text in a reply.

`/debug/rtt` streams from the RTT telnet port, which takes one client, so it
pauses a console capture of the same channel (`lager console NET:rtt0`) for
the length of the stream.

Module stubs follow test_debug_status_target_attached.py.
"""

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

from lager.debug import api, service  # noqa: E402
from lager.protocols.uart import console_client  # noqa: E402

SECRET = '/srv/private/token-1234'

OPENOCD_CHANNELS_FOUND = """Channels: up=2, down=1
Up-channels:
0: Terminal 1024 0
1: Log 512 0
Down-channels:
0: Terminal 16 0
"""


class _Recorder:
    def __init__(self):
        self.status = None
        self.payload = None

    def send_json_response(self, status_code, data):
        self.status = status_code
        self.payload = data


def _handler():
    handler = service.DebugServiceHandler.__new__(service.DebugServiceHandler)
    recorder = _Recorder()
    handler.send_json_response = recorder.send_json_response
    handler.send_error_response = lambda code, message: (
        recorder.send_json_response(code, {'error': message, 'status': 'error'}))
    return handler, recorder


PROBE = ('000051014439', 0, 2331, 2332, 2333, 9090)


def _probe_jlink(running, detect, data=None):
    handler, rec = _handler()
    with patch.object(service, 'resolve_backend', lambda net: service.BACKEND_JLINK), \
         patch.object(service, '_resolve_probe', lambda net: PROBE), \
         patch.object(service, '_resolve_device_type', lambda net: 'NRF52840_XXAA'), \
         patch.object(service, 'get_jlink_gdbserver_status',
                      lambda serial=None: {'running': running}), \
         patch.object(api, 'detect_and_configure_rtt', detect):
        handler.handle_rtt_probe(data or {'net': {'name': 'dbg'}, 'channel': 0})
    return rec


class _FakeRpc:
    def __init__(self, listing=None, fail=False):
        self.listing = listing
        self.fail = fail
        self.calls = []

    def __call__(self, port, timeout):
        self.port = port
        return self

    def rtt_setup(self, search_addr, search_size):
        self.calls.append(('setup', search_addr, search_size))

    def rtt_start(self):
        self.calls.append(('start',))
        if self.fail:
            raise service.OpenOcdRpcError(f'no control block ({SECRET})')

    def cmd(self, command):
        self.calls.append(('cmd', command))
        return self.listing


def _probe_openocd(running, rpc, channel=0):
    handler, rec = _handler()
    with patch.object(service, 'resolve_backend', lambda net: service.BACKEND_OPENOCD), \
         patch.object(service, '_resolve_probe', lambda net: PROBE), \
         patch.object(service, 'get_openocd_status', lambda serial=None: {'running': running}), \
         patch.object(service, 'OpenOcdRpc', rpc):
        handler.handle_rtt_probe({'net': {'name': 'dbg'}, 'channel': channel})
    return rec


class JLinkProbe(unittest.TestCase):

    def test_no_server_is_not_found_and_not_an_error(self):
        detect = MagicMock()
        rec = _probe_jlink(False, detect)
        self.assertEqual(rec.status, 200)
        self.assertEqual(rec.payload['found'], False)
        self.assertEqual(rec.payload['gdbserver_running'], False)
        detect.assert_not_called()

    def test_found_reports_the_address(self):
        detect = MagicMock(return_value={'found': True, 'address': '0x20001234', 'error': None})
        rec = _probe_jlink(True, detect)
        self.assertEqual(rec.status, 200)
        self.assertEqual(rec.payload['found'], True)
        self.assertEqual(rec.payload['address'], '0x20001234')
        self.assertEqual(rec.payload['backend'], service.BACKEND_JLINK)

    def test_not_found_yet(self):
        detect = MagicMock(return_value={'found': False, 'address': None,
                                         'error': 'RTT control block not found in RAM'})
        rec = _probe_jlink(True, detect)
        self.assertEqual((rec.status, rec.payload['found']), (200, False))
        self.assertTrue(rec.payload['gdbserver_running'])

    def test_search_overrides_reach_the_scan(self):
        detect = MagicMock(return_value={'found': False, 'address': None, 'error': None})
        _probe_jlink(True, detect, {'net': {'name': 'dbg'}, 'channel': 0,
                                    'search_addr': 0x20020000, 'search_size': 0x4000})
        kwargs = detect.call_args.kwargs
        self.assertEqual((kwargs['search_addr'], kwargs['search_size']), (0x20020000, 0x4000))
        self.assertEqual((kwargs['serial'], kwargs['gdb_port']), ('000051014439', 2331))

    def test_a_failure_is_500_without_the_exception_text(self):
        detect = MagicMock(side_effect=RuntimeError(f'gdb died reading {SECRET}'))
        rec = _probe_jlink(True, detect)
        self.assertEqual(rec.status, 500)
        self.assertNotIn(SECRET, str(rec.payload))

    def test_a_bad_channel_is_400(self):
        rec = _probe_jlink(True, MagicMock(), {'net': {'name': 'dbg'}, 'channel': 'x'})
        self.assertEqual(rec.status, 400)


class OpenOcdProbe(unittest.TestCase):

    def test_found_when_the_channel_is_listed(self):
        rpc = _FakeRpc(OPENOCD_CHANNELS_FOUND)
        rec = _probe_openocd(True, rpc, channel=1)
        self.assertEqual((rec.status, rec.payload['found']), (200, True))
        self.assertEqual([c[0] for c in rpc.calls], ['setup', 'start', 'cmd'])

    def test_a_channel_not_listed_is_not_found(self):
        rec = _probe_openocd(True, _FakeRpc(OPENOCD_CHANNELS_FOUND), channel=5)
        self.assertEqual(rec.payload['found'], False)

    def test_no_control_block_yet(self):
        rec = _probe_openocd(True, _FakeRpc(fail=True))
        self.assertEqual((rec.status, rec.payload['found']), (200, False))
        self.assertNotIn(SECRET, str(rec.payload))

    def test_no_openocd_running(self):
        rpc = _FakeRpc(OPENOCD_CHANNELS_FOUND)
        rec = _probe_openocd(False, rpc)
        self.assertEqual(rec.payload, {'found': False, 'address': None,
                                       'gdbserver_running': False,
                                       'backend': service.BACKEND_OPENOCD})
        self.assertEqual(rpc.calls, [])


class UpChannelListing(unittest.TestCase):

    def test_cases(self):
        f = service._rtt_up_channel_listed
        self.assertTrue(f(OPENOCD_CHANNELS_FOUND, 0))
        self.assertTrue(f(OPENOCD_CHANNELS_FOUND, 1))
        # Down-channel 0 exists, but only up-channels count.
        self.assertFalse(f('Up-channels:\nDown-channels:\n0: Terminal 16 0\n', 0))
        self.assertFalse(f('', 0))
        self.assertFalse(f(None, 0))


class RoutedUnderTheProbeLock(unittest.TestCase):

    def test_the_probe_is_a_locked_endpoint_with_a_handler(self):
        operation = service._PROBE_LOCKED_ENDPOINTS['/debug/rtt/probe']
        self.assertTrue(callable(getattr(service.DebugServiceHandler, f'handle_{operation}')))

    def test_the_stream_itself_stays_unlocked(self):
        self.assertNotIn('/debug/rtt', service._PROBE_LOCKED_ENDPOINTS)


class StreamPausesTheCapture(unittest.TestCase):

    def _run(self, data, stream_error=None):
        calls = []
        handler, _rec = _handler()

        def stream(d):
            calls.append(('stream', d.get('channel')))
            if stream_error:
                raise stream_error

        handler._stream_rtt = stream
        with patch.object(console_client, 'pause_capture',
                          lambda net, **kw: calls.append(('pause', net)) or 'lease-1'), \
             patch.object(console_client, 'resume_capture',
                          lambda net, lease, **kw: calls.append(('resume', net, lease))):
            if stream_error:
                with self.assertRaises(type(stream_error)):
                    handler.handle_rtt(data)
            else:
                handler.handle_rtt(data)
        return calls

    def test_pause_then_stream_then_resume(self):
        calls = self._run({'net': {'name': 'dbg'}, 'channel': 1})
        self.assertEqual(calls, [('pause', 'dbg:rtt1'), ('stream', 1),
                                 ('resume', 'dbg:rtt1', 'lease-1')])

    def test_resume_even_when_the_stream_fails(self):
        calls = self._run({'net': {'name': 'dbg'}}, stream_error=OSError('gone'))
        self.assertEqual(calls[-1], ('resume', 'dbg:rtt0', 'lease-1'))

    def test_no_net_name_streams_without_a_pause(self):
        calls = self._run({'net': {}, 'channel': 0})
        self.assertEqual(calls, [('stream', 0)])

    def test_capture_names(self):
        self.assertEqual(service._rtt_console_name({'net': {'name': 'dbg'}}), 'dbg:rtt0')
        self.assertIsNone(service._rtt_console_name({'net': {'name': 'dbg'}, 'channel': '1'}))
        self.assertIsNone(service._rtt_console_name({}))


if __name__ == '__main__':
    unittest.main()
