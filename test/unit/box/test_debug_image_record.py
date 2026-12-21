# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Flashes and erases update the DUT image record, and failures say why.

* ``/debug/flash`` records the image it programmed (hashed on the box, never
  trusted from the client), reports ``verified``, and on a failure adds
  ``reason`` -- and a ``fault`` object only when the probe, not the target
  or the image, failed.
* ``/debug/erase`` clears the record (full chip) or marks it ``modified``
  (a range).
* ``GET /debug/images`` serves the record; ``/health`` lists the features.
* ``DebugNet.flash()`` / ``erase()`` in a box script record too, with
  ``source: script``; a failed flash is a bench fault only when the probe
  failed, so a bad image ends a script with exit 1, not 12.
* ``PUT /nets/<name>/console`` saves the uart net ``--wait-boot`` watches.
"""

import base64
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask

from lager.cache import get_nets_cache
from lager.debug import failure, service
from lager.debug.probes import BACKEND_JLINK, BACKEND_OPENOCD
from lager.http_handlers import nets_handler
from lager.nets import debug_net
from lager.nets import net as net_module
from lager.util import dut_images

HEX = b':020000040000FA\n:00000001FF\n'
HEX_SHA = hashlib.sha256(HEX).hexdigest()
NET = {'name': 'swd', 'role': 'debug'}


class _Run:
    def __init__(self):
        self.status = None
        self.payload = None

    def send_json_response(self, status_code, data):
        self.status = status_code
        self.payload = data


def _handler(run, path='/'):
    handler = service.DebugServiceHandler.__new__(service.DebugServiceHandler)
    handler.send_json_response = run.send_json_response
    handler.send_error_response = lambda code, message: (
        run.send_json_response(code, {'error': message, 'status': 'error'}))
    handler.path = path
    return handler


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {dut_images.PATH_ENV:
                                      os.path.join(self.tmp.name, 'dut_images.json')})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(dut_images.RUN_ID_ENV, None)


def _jlink(**extra):
    patches = [
        patch.object(service.safety, 'check_destructive', lambda net, op: None),
        patch.object(service, '_resolve_device_type', lambda net: 'NRF52840_XXAA'),
        patch.object(service, 'resolve_backend', lambda net: BACKEND_JLINK),
        patch.object(service, '_resolve_probe',
                     lambda net: ('000123456789', 0, 2331, 2332, 2333, 9090)),
        patch.object(service, 'get_jlink_gdbserver_status', lambda serial=None: {'running': False}),
        patch.object(service, '_get_script_file', lambda net: None),
    ]
    patches += [patch.object(service, k, v) for k, v in extra.items()]
    return patches


def _run_with(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def _flash_jlink(lines, verdict, body=None):
    def fake_flash_device(files, **kwargs):
        yield from lines
        return verdict

    run = _Run()
    request = {'net': NET, 'hexfile': {'content': base64.b64encode(HEX).decode()}}
    request.update(body or {})
    _run_with(_jlink(flash_device=fake_flash_device),
              lambda: _handler(run).handle_flash(request))
    return run


class FlashRecordTests(_StoreCase):
    def test_a_flash_records_the_bytes_the_box_programmed(self):
        run = _flash_jlink(['O.K.'], None, {'image_meta': {
            'fileName': 'app.hex', 'version': '1.2', 'sha256': 'f' * 64,
            'git': {'describe': 'v1.2', 'commit': 'abc', 'dirty': False}}})
        # An older client may still send repository state; it is not kept.
        self.assertEqual(run.status, 200)
        self.assertIs(run.payload['verified'], True)
        image = run.payload['image']
        # The client's hash claim is ignored: the box hashes what it wrote.
        self.assertEqual(image['sha256'], HEX_SHA)
        self.assertEqual(image['bytes'], len(HEX))
        self.assertEqual((image['fileName'], image['version'], image['format']),
                         ('app.hex', '1.2', 'hex'))
        self.assertEqual(image['source'], 'cli')
        self.assertNotIn('git', image)
        self.assertEqual(dut_images.read('swd'), image)

    def test_an_old_client_without_image_meta_is_still_recorded(self):
        run = _flash_jlink(['O.K.'], None)
        self.assertEqual(run.payload['image']['sha256'], HEX_SHA)
        self.assertIsNone(run.payload['image']['fileName'])

    def test_an_inconclusive_compare_is_null_with_a_note(self):
        note = 'WARNING: uncached verify could not complete (timeout); see loadfile output above'
        run = _flash_jlink(['O.K.', note], None)
        self.assertIsNone(run.payload['verified'])
        self.assertEqual(run.payload['verify_note'], note)
        self.assertIsNone(run.payload['image']['verified'])

    def test_a_failed_flash_records_nothing_and_says_why(self):
        run = _flash_jlink(['Could not connect to target.'], 'Could not connect to target.')
        self.assertIs(run.payload['programmed'], False)
        self.assertEqual(run.payload['reason'], failure.TARGET_NOT_RESPONDING)
        self.assertNotIn('fault', run.payload)
        self.assertNotIn('image', run.payload)
        self.assertIsNone(dut_images.read('swd'))

    def test_a_probe_failure_carries_a_bench_fault(self):
        line = 'JLinkExe exited mid-session: Connecting to J-Link via USB...FAILED'
        run = _flash_jlink([line], line)
        self.assertEqual(run.payload['reason'], failure.PROBE_UNUSABLE)
        self.assertIs(run.payload['fault']['bench_fault'], True)
        self.assertEqual(run.payload['fault']['net'], 'swd')

    def test_a_failed_compare_is_verified_false(self):
        line = 'ERROR: Verify failed.'
        run = _flash_jlink([line], line)
        self.assertIs(run.payload['verified'], False)
        self.assertEqual(run.payload['reason'], failure.VERIFY_FAILED)

    def test_an_exception_is_a_classified_500(self):
        from lager.exceptions import DebugBackendError

        def boom(files, **kwargs):
            raise DebugBackendError('J-Link went away')
            yield  # pragma: no cover

        run = _Run()
        _run_with(_jlink(flash_device=boom), lambda: _handler(run).handle_flash(
            {'net': NET, 'hexfile': {'content': base64.b64encode(HEX).decode()}}))
        self.assertEqual(run.status, 500)
        self.assertEqual(run.payload['reason'], failure.PROBE_ERROR)
        self.assertIs(run.payload['fault']['bench_fault'], True)

    def test_openocd_records_too(self):
        run = _Run()
        patches = [
            patch.object(service.safety, 'check_destructive', lambda net, op: None),
            patch.object(service, '_resolve_device_type', lambda net: 'STM32F4'),
            patch.object(service, 'resolve_backend', lambda net: BACKEND_OPENOCD),
            patch.object(service, '_resolve_probe',
                         lambda net: ('FT01', 0, 2331, 2332, 2333, 9090)),
            patch.object(service, '_openocd_ports_for_slot', lambda slot: (4444, 6666)),
            patch.object(service, 'get_openocd_status', lambda serial=None: {'running': True}),
            patch.object(service, 'OpenOcdRpc', lambda **kw: MagicMock()),
            patch.object(service, 'flash_target', lambda *a, **kw: iter(['wrote 32 bytes'])),
        ]
        _run_with(patches, lambda: _handler(run).handle_flash({
            'net': NET, 'binfile': {'content': base64.b64encode(HEX).decode(),
                                    'address': 0x08000000}}))
        self.assertEqual(run.status, 200, run.payload)
        self.assertEqual(run.payload['image']['format'], 'bin')
        self.assertEqual(run.payload['image']['address'], 0x08000000)
        self.assertIs(run.payload['verified'], True)


class EraseRecordTests(_StoreCase):
    def _erase(self, plan, body=None):
        dut_images.record_flash('swd', sha256='a' * 64, size=1, fmt='hex')
        run = _Run()
        request = {'net': NET}
        request.update(body or {})
        _run_with(_jlink(jlink_erase_plan=lambda *a, **kw: plan,
                         chip_erase=lambda **kw: iter(['Erasing device...', 'Erasing done.'])),
                  lambda: _handler(run).handle_erase(request))
        return run

    def test_a_full_erase_clears_the_record(self):
        run = self._erase(None)
        self.assertEqual(run.status, 200, run.payload)
        self.assertEqual(run.payload['image']['state'], 'erased')
        self.assertIsNone(dut_images.read('swd')['sha256'])

    def test_a_range_erase_marks_it_modified(self):
        run = self._erase((0x1000, 0x1000, 'request'),
                          {'erase_start': 0x1000, 'erase_size': 0x1000})
        self.assertEqual(run.status, 200, run.payload)
        self.assertEqual(run.payload['image']['state'], 'modified')
        self.assertEqual(dut_images.read('swd')['sha256'], 'a' * 64)

    def test_a_failed_erase_changes_nothing(self):
        dut_images.record_flash('swd', sha256='a' * 64, size=1, fmt='hex')
        run = _Run()
        _run_with(_jlink(jlink_erase_plan=lambda *a, **kw: None,
                         chip_erase=lambda **kw: iter(['Could not connect to target.'])),
                  lambda: _handler(run).handle_erase({'net': NET}))
        self.assertEqual(run.status, 500)
        self.assertEqual(run.payload['reason'], failure.TARGET_NOT_RESPONDING)
        self.assertEqual(dut_images.read('swd')['state'], 'flashed')


class ImagesRouteTests(_StoreCase):
    def test_every_image(self):
        dut_images.record_flash('swd', sha256='a' * 64, size=1, fmt='hex')
        run = _Run()
        _handler(run, '/debug/images').do_GET()
        self.assertEqual(run.status, 200)
        self.assertEqual(run.payload['images']['swd']['sha256'], 'a' * 64)

    def test_one_net(self):
        dut_images.record_flash('swd', sha256='a' * 64, size=1, fmt='hex')
        run = _Run()
        _handler(run, '/debug/images?net=swd').do_GET()
        self.assertEqual(run.payload, {'net': 'swd', 'image': dut_images.read('swd')})
        _handler(run, '/debug/images?net=other').do_GET()
        self.assertIsNone(run.payload['image'])

    def test_health_lists_the_features(self):
        for feature in ('failure_reason', 'flash_verified', 'image_record'):
            self.assertIn(feature, service.SERVICE_FEATURES)


class ProbeBusyTests(unittest.TestCase):
    def test_a_busy_probe_is_a_503_with_a_reason(self):
        run = _Run()
        handler = _handler(run, '/debug/reset')
        handler.send_failure(503, 'busy', reason=failure.PROBE_BUSY)
        self.assertEqual(run.payload['reason'], failure.PROBE_BUSY)
        self.assertNotIn('fault', run.payload)


class DebugNetRecordTests(_StoreCase):
    def _net(self):
        self.assertTrue(debug_net._debug_available)
        return debug_net.DebugNet('swd', {'channel': 'NRF52840_XXAA',
                                          'instrument': 'debugger', 'debug_backend': 'jlink'})

    def _image(self):
        path = os.path.join(self.tmp.name, 'fw.hex')
        with open(path, 'wb') as f:
            f.write(HEX)
        return path

    def test_a_script_flash_is_recorded_as_the_script(self):
        def fake(files, **kwargs):
            yield 'O.K.'
            return None

        dbg = self._net()
        with patch.object(debug_net, 'flash_device', fake), \
             patch.dict(os.environ, {dut_images.RUN_ID_ENV: 'run-9'}):
            dbg.flash(self._image(), version='3.1')
        entry = dut_images.read('swd')
        self.assertEqual(entry['sha256'], HEX_SHA)
        self.assertEqual((entry['source'], entry['runId'], entry['version']),
                         ('script', 'run-9', '3.1'))
        self.assertEqual(dbg.last_flash['sha256'], HEX_SHA)

    def test_a_bad_image_is_not_a_bench_fault(self):
        def fake(files, **kwargs):
            yield 'Failed to download RAMCode!'
            return 'Failed to download RAMCode!'

        from lager.core import is_bench_fault
        with patch.object(debug_net, 'flash_device', fake):
            with self.assertRaises(RuntimeError) as caught:
                self._net().flash(self._image())
        self.assertFalse(is_bench_fault(caught.exception))
        self.assertEqual(caught.exception.reason, failure.PROGRAMMING_FAILED)
        self.assertIsNone(dut_images.read('swd'))

    def test_a_missing_probe_still_is(self):
        line = 'Connecting to J-Link via USB...FAILED'

        def fake(files, **kwargs):
            yield line
            return line

        from lager.core import is_bench_fault
        with patch.object(debug_net, 'flash_device', fake):
            with self.assertRaises(RuntimeError) as caught:
                self._net().flash(self._image())
        self.assertTrue(is_bench_fault(caught.exception))

    def test_a_script_erase_is_recorded(self):
        dut_images.record_flash('swd', sha256='a' * 64, size=1, fmt='hex')

        def fake_erase(**kwargs):
            yield 'Erasing done.'
            return None

        with patch.object(debug_net, 'chip_erase', fake_erase), \
             patch('lager.debug.api.jlink_erase_plan', lambda *a, **kw: None):
            self._net().erase()
        entry = dut_images.read('swd')
        self.assertEqual((entry['state'], entry['source']), ('erased', 'script'))


class ConsoleNetEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'saved_nets.json')
        with open(self.path, 'w') as f:
            json.dump([
                {'name': 'swd', 'role': 'debug', 'instrument': 'J-Link',
                 'address': 'USB0::0x1366::0x0101::000123456789::INSTR'},
                {'name': 'uart1', 'role': 'uart', 'instrument': 'FTDI',
                 'address': 'serial://0403:6001/serial/A1'},
                {'name': 'vbat', 'role': 'power-supply', 'instrument': 'X', 'address': 'Y'},
            ], f)
        self._orig = net_module.LOCAL_NETS_PATH
        net_module.LOCAL_NETS_PATH = self.path
        self.cache = get_nets_cache()
        self._orig_cache = self.cache._path
        self.cache._path = self.path
        self.cache.invalidate()
        app = Flask(__name__)
        nets_handler.register_nets_routes(app)
        self.client = app.test_client()

    def tearDown(self):
        net_module.LOCAL_NETS_PATH = self._orig
        self.cache._path = self._orig_cache
        self.cache.invalidate()
        self.tmp.cleanup()

    def record(self, name):
        with open(self.path) as f:
            return next(n for n in json.load(f) if n['name'] == name)

    def test_sets_and_clears_it_leaving_the_rest_alone(self):
        before = self.record('swd')
        res = self.client.put('/nets/swd/console', json={'console_net': 'uart1'})
        self.assertEqual(res.status_code, 200, res.get_json())
        after = self.record('swd')
        self.assertEqual(after['console_net'], 'uart1')
        self.assertEqual({k: v for k, v in after.items() if k != 'console_net'}, before)
        res = self.client.put('/nets/swd/console', json={'console_net': None})
        self.assertEqual(res.status_code, 200)
        self.assertNotIn('console_net', self.record('swd'))

    def test_refuses_what_it_cannot_honor(self):
        self.assertEqual(self.client.put('/nets/uart1/console',
                                         json={'console_net': 'uart1'}).status_code, 404)
        self.assertEqual(self.client.put('/nets/swd/console',
                                         json={'console_net': 'vbat'}).status_code, 400)
        self.assertEqual(self.client.put('/nets/swd/console', json={}).status_code, 400)
        self.assertEqual(self.client.put('/nets/swd/console',
                                         json={'console_net': 7}).status_code, 400)


if __name__ == '__main__':
    unittest.main()
