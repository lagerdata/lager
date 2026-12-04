# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""FTDI power-up levels: lager.io.gpio.power_up.ftdi.

An FTDI part keeps no power-up state for its ADBUS pins: they come up as
pulled-up inputs and read HIGH. So the declared level is kept on the box, in
a record keyed like the GPIO driver's output cache, and the driver drives it
when it finds a power-cycled channel (``test_ftdi_driver_addressing.py``
covers that half). These tests pin the backend: what a check reports, what
an apply drives and records, and what it refuses.

Drivers are real ``FT232HGPIO`` objects with the USB probe and ``output``
replaced; no pyftdi, no hardware.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from lager.exceptions import GPIOBackendError
from lager.io.gpio.ft232h_gpio import FT232HGPIO, HOLD_LATENCY
from lager.io.gpio.power_up import PowerUpError, backend_for
from lager.io.gpio.power_up import ftdi as pu

FT4232H = '6011'


class _Fixture(unittest.TestCase):
    latency = HOLD_LATENCY
    serial = 'FT1'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record_path = os.path.join(self.tmp.name, 'power_up.json')
        self.drivers = {}
        self.probes = []

        def probe(url):
            self.probes.append(url)
            return self.latency, self.serial

        disp = types.ModuleType('lager.io.gpio.dispatcher')
        disp._dispatcher = mock.MagicMock()
        disp._dispatcher._resolve_net_and_driver.side_effect = (
            lambda name: (self.drivers[name], None))
        import lager.io.gpio as pkg
        for p in (mock.patch.dict(sys.modules, {'lager.io.gpio.dispatcher': disp}),
                  mock.patch.object(pkg, 'dispatcher', disp, create=True),
                  mock.patch.object(pu, 'RECORD_FILE', self.record_path),
                  mock.patch.object(FT232HGPIO, '_probe_channel',
                                    staticmethod(probe))):
            p.start()
            self.addCleanup(p.stop)

    def add(self, name, pin, **kw):
        drv = FT232HGPIO(name, pin, **kw)
        drv.output = mock.MagicMock(name=f'{name}.output')
        self.drivers[name] = drv
        return drv

    def record(self):
        with open(self.record_path) as f:
            return json.load(f)

    def run_backend(self, mode, nets):
        return backend_for('FTDI_FT232H').run(mode, nets)


class PlanTests(_Fixture):

    def test_nothing_recorded_reads_as_none_and_out_of_sync(self):
        self.add('PUMP', 3)
        report = self.run_backend('plan', [{'name': 'PUMP', 'power_up': 'low'}])
        self.assertEqual(report['model'], 'FT232H')
        self.assertEqual(report['serial'], 'FT1')
        self.assertEqual(report['pins'], [{'dio_name': 'AD3', 'declared': 'low',
                                           'stored': 'none', 'net': 'PUMP', 'dio': 3}])
        self.assertFalse(report['in_sync'])
        self.assertTrue(report['held'])
        self.drivers['PUMP'].output.assert_not_called()

    def test_a_matching_record_is_in_sync(self):
        pu.save_record({'FT1:A:3': {'level': 'low', 'net': 'PUMP'}}, self.record_path)
        self.add('PUMP', 3)
        report = self.run_backend('plan', [{'name': 'PUMP', 'power_up': 'low'}])
        self.assertTrue(report['in_sync'])
        self.assertEqual(report['pins'][0]['stored'], 'low')

    def test_a_record_for_a_pin_no_longer_declared_is_drift(self):
        pu.save_record({'FT1:A:3': {'level': 'low', 'net': 'PUMP'},
                        'FT1:A:5': {'level': 'high', 'net': 'OLD'},
                        'OTHER:A:5': {'level': 'high', 'net': 'ELSEWHERE'}},
                       self.record_path)
        self.add('PUMP', 3)
        report = self.run_backend('plan', [{'name': 'PUMP', 'power_up': 'low'}])
        self.assertEqual(report['stale'], ['FT1:A:5'])
        self.assertFalse(report['in_sync'])

    def test_a_power_cycled_channel_is_reported_not_held(self):
        self.latency = 16
        self.add('PUMP', 3)
        report = self.run_backend('plan', [{'name': 'PUMP', 'power_up': 'low'}])
        self.assertFalse(report['held'])

    def test_a_part_not_on_usb_is_an_error(self):
        self.latency = self.serial = None
        self.add('PUMP', 3)
        with self.assertRaises(PowerUpError):
            self.run_backend('plan', [{'name': 'PUMP', 'power_up': 'low'}])

    def test_channels_of_one_part_are_kept_apart(self):
        self.add('A3', 3, pid=FT4232H, interface='A')
        self.add('B3', 3, pid=FT4232H, interface='B')
        report = self.run_backend('plan', [{'name': 'A3', 'power_up': 'low'},
                                           {'name': 'B3', 'power_up': 'high'}])
        self.assertEqual([(p['dio_name'], p['declared']) for p in report['pins']],
                         [('AD3', 'low'), ('B:AD3', 'high')])
        self.assertEqual(len(self.probes), 2)

    def test_undeclared_nets_are_skipped(self):
        self.add('PUMP', 3)
        report = self.run_backend('plan', [{'name': 'PUMP', 'power_up': None}])
        self.assertEqual(report['pins'], [])
        self.assertTrue(report['in_sync'])


class ApplyTests(_Fixture):

    def test_drives_then_records_the_declared_levels(self):
        self.add('PUMP', 3)
        self.add('EN', 5)
        report = self.run_backend('apply', [{'name': 'PUMP', 'power_up': 'low'},
                                            {'name': 'EN', 'power_up': 'high'}])
        self.drivers['PUMP'].output.assert_called_once_with(0)
        self.drivers['EN'].output.assert_called_once_with(1)
        self.assertEqual(self.record(), {'FT1:A:3': {'level': 'low', 'net': 'PUMP'},
                                         'FT1:A:5': {'level': 'high', 'net': 'EN'}})
        self.assertTrue(report['written'])
        self.assertTrue(report['in_sync'])

    def test_in_sync_drives_and_writes_nothing(self):
        pu.save_record({'FT1:A:3': {'level': 'low', 'net': 'PUMP'}}, self.record_path)
        before = os.stat(self.record_path).st_mtime_ns
        self.add('PUMP', 3)
        report = self.run_backend('apply', [{'name': 'PUMP', 'power_up': 'low'}])
        self.drivers['PUMP'].output.assert_not_called()
        self.assertFalse(report['written'])
        self.assertEqual(os.stat(self.record_path).st_mtime_ns, before)

    def test_stale_entries_for_this_part_are_removed_others_kept(self):
        pu.save_record({'FT1:A:5': {'level': 'high', 'net': 'OLD'},
                        'OTHER:A:5': {'level': 'high', 'net': 'ELSEWHERE'}},
                       self.record_path)
        self.add('PUMP', 3)
        self.run_backend('apply', [{'name': 'PUMP', 'power_up': 'low'}])
        self.assertEqual(set(self.record()), {'FT1:A:3', 'OTHER:A:5'})

    def test_a_failed_drive_leaves_the_record_untouched(self):
        self.add('PUMP', 3).output.side_effect = RuntimeError('usb gone')
        with self.assertRaises(RuntimeError):
            self.run_backend('apply', [{'name': 'PUMP', 'power_up': 'low'}])
        self.assertFalse(os.path.exists(self.record_path))


class RefusalTests(_Fixture):

    def test_an_acbus_pin_is_refused(self):
        # The driver refuses an ACBUS gpio net outright, so no plan reaches it.
        with self.assertRaises(GPIOBackendError):
            self.add('AC', 'AC2')
        problem = backend_for('FTDI_FT232H').validate({'name': 'AC', 'pin': 'AC2'})
        self.assertIn('ACBUS', problem)

    def test_a_non_ftdi_driver_is_refused(self):
        self.drivers['X'] = mock.MagicMock()
        with self.assertRaises(PowerUpError):
            self.run_backend('plan', [{'name': 'X', 'power_up': 'low'}])

    def test_two_nets_on_one_pin_with_different_levels_are_refused(self):
        self.add('A', 3)
        self.add('B', 3)
        with self.assertRaises(PowerUpError):
            self.run_backend('plan', [{'name': 'A', 'power_up': 'low'},
                                      {'name': 'B', 'power_up': 'high'}])


class RecordTests(unittest.TestCase):

    def test_levels_for_channel_reads_one_channel_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'r.json')
            pu.save_record({'FT1:A:3': {'level': 'low'}, 'FT1:B:3': {'level': 'high'},
                            'FT1:A:9': {'level': 'high'}, 'FT1:A:x': {'level': 'low'},
                            'FT1:A:4': {'level': 'bogus'}}, path)
            self.assertEqual(pu.levels_for_channel('FT1:A:', path), {3: 'low'})

    def test_a_missing_or_corrupt_record_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'r.json')
            self.assertEqual(pu.load_record(path), {})
            with open(path, 'w') as f:
                f.write('[1, 2')
            self.assertEqual(pu.load_record(path), {})

    def test_the_backend_describes_host_storage(self):
        described = backend_for('FTDI_FT4232H').describe()
        self.assertEqual(described['backend'], 'ftdi')
        self.assertEqual(described['storage'], 'host')
        self.assertIn('pull-down', described['coverage'])


if __name__ == '__main__':
    unittest.main()
