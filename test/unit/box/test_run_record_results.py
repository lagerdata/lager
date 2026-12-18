# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``results`` / ``resultsSummary`` in the run record (v1.1).

The box hands every run a results file (``LAGER_RUN_RESULTS``); lager.testing
writes to it. These tests pin the three promises the record makes about it: a
run that reported nothing has a record exactly as before v1.1, a run that did
gets both fields and still validates against the schema, and a run lost to a
restart keeps what it had reported.
"""

import io
import json
import os

import jsonschema
import pytest

from lager.python import run_record as rr

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
SCHEMA_PATH = os.path.join(REPO_ROOT, 'docs', 'reference', 'run-record.v1.schema.json')


@pytest.fixture(scope='module')
def validator():
    with open(SCHEMA_PATH) as f:
        return jsonschema.Draft202012Validator(json.load(f))


@pytest.fixture
def root(tmp_path, monkeypatch):
    path = tmp_path / 'run_records'
    monkeypatch.setenv(rr.ROOT_ENV, str(path))
    monkeypatch.setenv(rr.OUTPUT_ROOT_ENV, str(tmp_path / 'out'))
    return str(path)


@pytest.fixture
def etc(tmp_path):
    etc = tmp_path / 'etc_lager'
    etc.mkdir()
    (etc / 'saved_nets.json').write_text('[]')
    host = tmp_path / 'host_etc'
    host.mkdir()
    return str(etc), str(host)


def begin(etc, **kwargs):
    etc_dir, host_dir = etc
    kwargs.setdefault('script_file', io.BytesIO(b'print("hi")\n'))
    kwargs.setdefault('script_name', 'rtd.py')
    return rr.RunRecorder.begin('7d0c3c4e-1a2b-4c5d-8e9f-0a1b2c3d4e5f', etc=etc_dir,
                                host_etc=host_dir, sys_devices='/nonexistent', **kwargs)


def final(root, run_id):
    with open(os.path.join(root, 'final', f'{run_id}.json')) as f:
        return json.load(f)


def report(recorder, *lines):
    with open(recorder.env[rr.RESULTS_ENV], 'a') as f:
        for line in lines:
            f.write(json.dumps(line) + '\n')


def test_the_run_is_told_where_to_write(root, etc):
    recorder = begin(etc)
    assert recorder.env[rr.RESULTS_ENV] == os.path.join(root, 'open', f'{recorder.run_id}.results')


def test_a_run_that_reports_nothing_has_no_results_fields(root, etc, validator):
    recorder = begin(etc)
    recorder.finalize(0)
    record = final(root, recorder.run_id)
    validator.validate(record)
    assert 'results' not in record and 'resultsSummary' not in record
    assert 'runner' not in record['code']


def test_a_pytest_run_records_its_tests(root, etc, validator):
    recorder = begin(etc, runner='pytest', script_name='test_power.py')
    report(recorder,
           {'kind': 'measurement', 'nodeid': 'test_power.py::test_rail', 'name': 'vout',
            'value': 3.3, 'lo': 3.2, 'hi': 3.4, 'unit': 'V', 'ok': True},
           {'kind': 'result', 'nodeid': 'test_power.py::test_rail', 'outcome': 'passed',
            'errorKind': None, 'durationS': 0.4, 'message': None},
           {'kind': 'session', 'nodeid': None, 'pytestExitStatus': 0, 'reason': None})
    recorder.finalize(0)
    record = final(root, recorder.run_id)
    validator.validate(record)
    assert record['code']['runner'] == 'pytest'
    assert record['results'][0]['measurements'][0]['name'] == 'vout'
    assert record['resultsSummary']['passed'] == 1
    assert os.listdir(os.path.join(root, 'open')) == []


def test_a_pytest_folder_run_names_the_folder_as_its_entrypoint():
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('test_a.py', 'def test_x(): pass\n')
    buf.seek(0)
    code = rr.describe_code(module_zip=buf, runner='pytest')
    assert code['entrypoint'] == '.' and code['runner'] == 'pytest'
    assert rr.describe_code(module_zip=buf)['entrypoint'] == 'main.py'


def test_a_plain_script_measurement_is_one_entry_named_after_it(root, etc, validator):
    recorder = begin(etc)
    report(recorder, {'kind': 'measurement', 'nodeid': None, 'name': 'i', 'value': 0.2,
                      'lo': None, 'hi': 0.1, 'unit': 'A', 'ok': False})
    recorder.finalize(0)
    record = final(root, recorder.run_id)
    validator.validate(record)
    assert record['results'][0]['nodeid'] == 'rtd.py'
    assert record['results'][0]['outcome'] == 'failed'


def test_a_lost_run_keeps_what_it_reported(root, etc, validator):
    recorder = begin(etc, runner='pytest')
    report(recorder,
           {'kind': 'result', 'nodeid': 't.py::a', 'outcome': 'passed', 'errorKind': None,
            'durationS': 0.1, 'message': None},
           {'kind': 'measurement', 'nodeid': 't.py::b', 'name': 'v', 'value': 1, 'ok': True})
    assert rr.sweep_lost() == 1
    record = final(root, recorder.run_id)
    validator.validate(record)
    assert [r['outcome'] for r in record['results']] == ['passed', 'error']
    assert os.listdir(os.path.join(root, 'open')) == []
