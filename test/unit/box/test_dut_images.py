# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The DUT image record (``lager.util.dut_images``) and ``dutState`` in run records.

The box records the image lager last wrote to each debug net's target. A full
erase clears it, a range erase marks it ``modified``, and nothing else
changes it. Every run record carries the entries as they stood when the run
started (``dutState.firmware``), plus ``firmwareAtEnd`` when the run changed
them.
"""

import io
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import jsonschema

from lager.debug import failure
from lager.python import run_record
from lager.util import dut_images

SHA = 'a' * 64
SHA2 = 'b' * 64
_DOCS = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..', '..',
                                      'docs', 'reference'))


class _Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'dut_images.json')
        env = patch.dict(os.environ, {dut_images.PATH_ENV: self.path})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(dut_images.RUN_ID_ENV, None)

    def tearDown(self):
        self.tmp.cleanup()

    def flash(self, net='debug1', sha=SHA, **kw):
        kw.setdefault('size', 1234)
        kw.setdefault('file_name', '/build/out/app.hex')
        kw.setdefault('fmt', 'hex')
        return dut_images.record_flash(net, sha256=sha, **kw)


class RecordTests(_Store):
    def test_a_flash_records_what_was_written(self):
        entry = self.flash(version='1.4.2', verified=True)
        self.assertEqual(entry['state'], 'flashed')
        self.assertEqual(entry['sha256'], SHA)
        self.assertEqual(entry['fileName'], 'app.hex')
        self.assertEqual(entry['format'], 'hex')
        self.assertEqual(entry['bytes'], 1234)
        self.assertEqual(entry['version'], '1.4.2')
        self.assertNotIn('git', entry)
        self.assertIs(entry['verified'], True)
        self.assertEqual(entry['source'], 'cli')
        self.assertEqual(entry['note'], 'last written by lager')
        self.assertEqual(dut_images.read('debug1'), entry)

    def test_an_older_entry_loses_its_git_field(self):
        # Written by a box before the record dropped repository state.
        path = dut_images.store_path()
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'schema': 'lager.dut-images/v1', 'nets': {'debug1': {
                'net': 'debug1', 'state': 'flashed', 'sha256': SHA, 'git': {'commit': 'abc'},
            }}}, f)
        self.assertNotIn('git', dut_images.read('debug1'))
        self.assertNotIn('git', dut_images.snapshot()[0])
        self.assertNotIn('git', dut_images.record_erase('debug1', full=False))

    def test_nets_are_kept_apart(self):
        self.flash('a', SHA)
        self.flash('b', SHA2)
        self.assertEqual(dut_images.read('a')['sha256'], SHA)
        self.assertEqual(dut_images.read('b')['sha256'], SHA2)
        self.assertEqual([e['net'] for e in dut_images.snapshot()], ['a', 'b'])

    def test_a_full_erase_clears_the_image(self):
        self.flash()
        entry = dut_images.record_erase('debug1', full=True)
        self.assertEqual(entry['state'], 'erased')
        for key in ('sha256', 'fileName', 'format', 'bytes', 'flashedAt', 'version',
                    'verified'):
            self.assertIsNone(entry[key], key)

    def test_a_range_erase_keeps_the_image_but_marks_it_modified(self):
        self.flash()
        entry = dut_images.record_erase('debug1', full=False)
        self.assertEqual(entry['state'], 'modified')
        self.assertEqual(entry['sha256'], SHA)

    def test_a_range_erase_of_an_erased_target_stays_erased(self):
        dut_images.record_erase('debug1', full=True)
        self.assertEqual(dut_images.record_erase('debug1', full=False)['state'], 'erased')

    def test_a_range_erase_with_no_image_has_every_field(self):
        entry = dut_images.record_erase('debug1', full=False)
        self.assertEqual(entry['state'], 'modified')
        self.assertIsNone(entry['sha256'])
        self.assertIn('fileName', entry)

    def test_a_flash_after_an_erase_records_the_new_image(self):
        self.flash()
        dut_images.record_erase('debug1', full=True)
        entry = self.flash(sha=SHA2)
        self.assertEqual((entry['state'], entry['sha256']), ('flashed', SHA2))

    def test_the_run_id_comes_from_the_environment(self):
        with patch.dict(os.environ, {dut_images.RUN_ID_ENV: 'run-42'}):
            entry = self.flash(source='script')
        self.assertEqual((entry['source'], entry['runId']), ('script', 'run-42'))

    def test_a_corrupt_file_reads_as_empty_and_is_rewritten(self):
        with open(self.path, 'w') as f:
            f.write('{not json')
        self.assertEqual(dut_images.read(), {})
        self.flash()
        self.assertEqual(dut_images.read('debug1')['sha256'], SHA)

    def test_an_unwritable_store_never_raises(self):
        with patch.dict(os.environ, {dut_images.PATH_ENV: '/nonexistent/dir/x.json'}), \
             patch.object(dut_images.os, 'makedirs', side_effect=PermissionError('no')):
            self.assertIsNone(self.flash())
            self.assertIsNone(dut_images.record_erase('debug1', full=True))

    def test_concurrent_writers_lose_nothing(self):
        threads = [threading.Thread(target=self.flash, args=(f'net{i}',)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(dut_images.read()), 16)
        with open(self.path) as f:
            self.assertEqual(json.load(f)['schema'], 'lager.dut-images/v1')

    def test_long_text_is_cut(self):
        entry = self.flash(version='v' * 1000)
        self.assertEqual(len(entry['version']), dut_images.MAX_TEXT)


class VerifyOutcomeTests(unittest.TestCase):
    def test_a_clean_flash_is_verified(self):
        self.assertEqual(failure.verify_outcome(['Flash download: ... O.K.']), (True, None))

    def test_a_skipped_uncached_verify_is_inconclusive(self):
        line = 'WARNING: uncached verify skipped - could not read /tmp/x.bin on disk (boom)'
        verified, note = failure.verify_outcome(['O.K.', line])
        self.assertIsNone(verified)
        self.assertEqual(note, line)

    def test_an_incomplete_uncached_verify_is_inconclusive(self):
        verified, _note = failure.verify_outcome(
            ['WARNING: uncached verify could not complete (timeout); see loadfile output above'])
        self.assertIsNone(verified)


class ClassifyTests(unittest.TestCase):
    """Bench (exit 12) only when the probe failed; never for an unanswering target."""

    def test_probe_trouble_is_a_bench_fault(self):
        for text in ('Connecting to J-Link via USB...FAILED',
                     'JLinkExe exited mid-session',
                     'Error: open failed',
                     'No J-Link found'):
            self.assertEqual(failure.classify(text), (failure.PROBE_UNUSABLE, True), text)

    def test_a_target_that_does_not_answer_is_not(self):
        for text in ('ERROR: Could not connect to target.', 'Failed to power up DAP',
                     'Error connecting DP: cannot read IDR'):
            self.assertEqual(failure.classify(text),
                             (failure.TARGET_NOT_RESPONDING, False), text)

    def test_image_failures_are_not(self):
        self.assertEqual(failure.classify('ERROR: Verify failed.'),
                         (failure.VERIFY_FAILED, False))
        self.assertEqual(failure.classify('Failed to download RAMCode!'),
                         (failure.PROGRAMMING_FAILED, False))

    def test_probe_lines_win_over_the_target_lines_they_leave_behind(self):
        text = 'Connecting to J-Link via USB...FAILED\nCould not connect to target.'
        self.assertEqual(failure.classify(text)[0], failure.PROBE_UNUSABLE)

    def test_a_bench_fault_exception_is_a_probe_error(self):
        from lager.exceptions import DebugBackendError
        self.assertEqual(failure.classify('', DebugBackendError('the probe went away')),
                         (failure.PROBE_ERROR, True))

    def test_an_unknown_failure_has_no_reason(self):
        self.assertEqual(failure.classify('something odd'), (None, False))

    def test_failure_body_adds_a_fault_only_for_the_bench(self):
        body = failure.failure_body('Connecting to J-Link via USB...FAILED', net_name='swd')
        self.assertEqual(body['reason'], failure.PROBE_UNUSABLE)
        self.assertIs(body['fault']['bench_fault'], True)
        self.assertEqual(body['fault']['net'], 'swd')
        body = failure.failure_body('Could not connect to target.', net_name='swd')
        self.assertEqual(body['reason'], failure.TARGET_NOT_RESPONDING)
        self.assertNotIn('fault', body)


class RunRecordDutStateTests(_Store):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp.name, 'records')
        etc = os.path.join(self.tmp.name, 'etc')
        host = os.path.join(self.tmp.name, 'host_etc')
        os.makedirs(etc)
        os.makedirs(host)
        with open(os.path.join(etc, 'version'), 'w') as f:
            f.write('0.71.0|0.71.0\n')
        with open(os.path.join(etc, 'saved_nets.json'), 'w') as f:
            f.write('[]')
        with open(os.path.join(host, 'hostname'), 'w') as f:
            f.write('bench\n')
        self.etc = (etc, host)
        out = os.path.join(self.tmp.name, 'out')
        os.makedirs(out)
        env = patch.dict(os.environ, {run_record.OUTPUT_ROOT_ENV: os.path.join(out, 'runs')})
        env.start()
        self.addCleanup(env.stop)
        from lager.binaries import store
        roots = patch.object(store, 'ALLOWED_DOWNLOAD_ROOTS', (out,))
        roots.start()
        self.addCleanup(roots.stop)

    def begin(self, run_id):
        return run_record.RunRecorder.begin(
            run_id, script_file=io.BytesIO(b'print(1)\n'), script_name='t.py',
            root=self.root, etc=self.etc[0], host_etc=self.etc[1], sys_devices='/nonexistent')

    def _final(self, rec):
        with open(os.path.join(self.root, 'final', f'{rec.run_id}.json')) as f:
            return json.load(f)

    def test_a_run_names_the_firmware_it_started_against(self):
        self.flash(version='2.0')
        rec = self.begin('run-a')
        rec.finalize(0)
        state = self._final(rec)['dutState']
        self.assertEqual([e['sha256'] for e in state['firmware']], [SHA])
        self.assertEqual(state['firmware'][0]['version'], '2.0')
        self.assertNotIn('firmwareAtEnd', state)

    def test_a_flash_during_the_run_adds_firmware_at_end(self):
        self.flash()
        rec = self.begin('run-b')
        self.flash(sha=SHA2, source='script', run_id='run-b')
        rec.finalize(0)
        state = self._final(rec)['dutState']
        self.assertEqual(state['firmware'][0]['sha256'], SHA)
        self.assertEqual(state['firmwareAtEnd'][0]['sha256'], SHA2)
        self.assertEqual(state['firmwareAtEnd'][0]['runId'], 'run-b')

    def test_no_record_is_an_empty_list(self):
        rec = self.begin('run-c')
        rec.finalize(0)
        self.assertEqual(self._final(rec)['dutState'], {'firmware': []})

    def test_an_unreadable_record_is_null_and_the_run_still_records(self):
        with patch.object(dut_images, 'snapshot', side_effect=RuntimeError('boom')):
            rec = self.begin('run-d')
            rec.finalize(0)
        self.assertIsNone(self._final(rec)['dutState'])

    def test_the_script_is_told_its_run_id(self):
        rec = self.begin('run-e')
        self.assertEqual(rec.env[run_record.RUN_ID_ENV], 'run-e')
        rec.finalize(0)

    def test_the_record_validates_against_the_schema(self):
        with open(os.path.join(_DOCS, 'run-record.v1.schema.json')) as f:
            schema = json.load(f)
        self.flash(version='2.0', verified=True)
        dut_images.record_erase('other', full=False)
        rec = self.begin('run-f')
        self.flash(sha=SHA2, fmt='bin', address=0x08000000, source='script')
        rec.finalize(0)
        jsonschema.Draft202012Validator(schema).validate(self._final(rec))

    def test_a_record_without_dut_state_still_validates(self):
        with open(os.path.join(_DOCS, 'run-record.v1.schema.json')) as f:
            schema = json.load(f)
        with open(os.path.join(_DOCS, 'run-record.v1.example.json')) as f:
            example = json.load(f)
        example.pop('dutState', None)
        jsonschema.Draft202012Validator(schema).validate(example)


if __name__ == '__main__':
    unittest.main()
