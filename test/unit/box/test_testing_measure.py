# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""lager.testing.measure() / check(), and how the box reads what they write.

The two functions have to work in three places: under ``lager python`` (they
write the run's results file), anywhere else (they only return a verdict), and
inside a test the plugin is running (a failure is also queued for the test).
The box half, ``run_record.read_results``, turns the lines into the record's
``results[]``, bounded and shape-checked.
"""

import json
import os

import jsonschema
import pytest

from lager import testing
from lager.python import run_record as rr

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
SCHEMA_PATH = os.path.join(REPO_ROOT, 'docs', 'reference', 'run-record.v1.schema.json')


@pytest.fixture
def results_file(tmp_path, monkeypatch):
    path = tmp_path / 'run.results'
    monkeypatch.setenv(testing.RESULTS_ENV, str(path))
    return path


@pytest.fixture(autouse=True)
def no_current_test():
    testing._set_current(None)
    yield
    testing._set_current(None)


def _lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_the_env_names_agree():
    assert testing.RESULTS_ENV == rr.RESULTS_ENV


class TestOutsideARun:
    def test_measure_returns_the_verdict_and_writes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.delenv(testing.RESULTS_ENV, raising=False)
        monkeypatch.chdir(tmp_path)
        assert testing.measure('vout', 3.3, lo=3.2, hi=3.4, unit='V') is True
        assert testing.measure('vout', 3.5, lo=3.2, hi=3.4) is False
        assert testing.check(1 == 1, 'fine') is True
        assert testing.check(0, 'not fine') is False
        assert os.listdir(tmp_path) == []

    def test_a_plain_script_failure_is_not_queued(self, monkeypatch):
        monkeypatch.delenv(testing.RESULTS_ENV, raising=False)
        testing.measure('vout', 9, hi=1)
        assert testing._take_failures() == []


class TestInARun:
    def test_measure_writes_one_line(self, results_file):
        testing.measure('rail.3v3', 3.31, lo=3.2, hi=3.4, unit='V')
        assert _lines(results_file) == [{
            'kind': 'measurement', 'name': 'rail.3v3', 'value': 3.31, 'lo': 3.2, 'hi': 3.4,
            'unit': 'V', 'ok': True, 'nodeid': None}]

    def test_limits_are_inclusive_and_optional(self, results_file):
        assert testing.measure('a', 3.2, lo=3.2, hi=3.4)
        assert testing.measure('b', 3.4, lo=3.2, hi=3.4)
        assert testing.measure('c', -5, hi=0)
        assert testing.measure('d', 5)
        assert not testing.measure('e', 3.1999, lo=3.2)

    def test_check_writes_its_message(self, results_file):
        testing.check(False, 'banner seen')
        assert _lines(results_file)[0] == {'kind': 'check', 'message': 'banner seen',
                                           'ok': False, 'nodeid': None}

    def test_inside_a_test_lines_carry_the_nodeid_and_failures_queue(self, results_file):
        testing._set_current('test_x.py::test_a')
        testing.measure('i', 0.5, hi=0.1, unit='A')
        testing.check(False, 'second')
        assert {line['nodeid'] for line in _lines(results_file)} == {'test_x.py::test_a'}
        failures = testing._take_failures()
        assert len(failures) == 2
        assert "measurement 'i' = 0.5 A is outside [-inf, 0.1]" in failures[0]
        assert failures[1] == 'check failed: second'
        assert testing._take_failures() == []


class TestRefusals:
    @pytest.mark.parametrize('name', ['', '.x', 'a b', 'x' * 129, 7, 'a\n'])
    def test_bad_names(self, name):
        with pytest.raises(ValueError):
            testing.measure(name, 1)

    @pytest.mark.parametrize('value', [float('nan'), float('inf'), True, '3.3', None, 2 ** 53])
    def test_bad_values(self, value):
        with pytest.raises(ValueError):
            testing.measure('v', value)

    def test_lo_above_hi(self):
        with pytest.raises(ValueError):
            testing.measure('v', 1, lo=2, hi=1)

    def test_long_unit(self):
        with pytest.raises(ValueError):
            testing.measure('v', 1, unit='x' * 33)


# ----------------------------------------------------- the box's reader ---

@pytest.fixture(scope='module')
def results_validator():
    with open(SCHEMA_PATH) as f:
        schema = json.load(f)
    sub = dict(schema['properties']['results'], **{'$defs': schema['$defs']})
    return jsonschema.Draft202012Validator(sub)


def _write(path, *lines):
    path.write_text(''.join(json.dumps(line) + '\n' for line in lines) + 'not json\n[]\n')


class TestReadResults:
    def test_no_file_means_no_results(self, tmp_path):
        assert rr.read_results(str(tmp_path / 'absent')) == (None, None)

    def test_pytest_lines_become_entries(self, tmp_path, results_validator):
        path = tmp_path / 'r'
        _write(path,
               {'kind': 'measurement', 'nodeid': 't.py::a', 'name': 'v', 'value': 3.3,
                'lo': 3, 'hi': 4, 'unit': 'V', 'ok': True},
               {'kind': 'result', 'nodeid': 't.py::a', 'outcome': 'passed', 'errorKind': None,
                'durationS': 0.25, 'message': None},
               {'kind': 'result', 'nodeid': 't.py::b', 'outcome': 'failed', 'errorKind': 'bench',
                'durationS': 1.5, 'message': 'supply gone'},
               {'kind': 'session', 'pytestExitStatus': 1, 'reason': None})
        results, summary = rr.read_results(str(path), 'ignored', 12)
        results_validator.validate(results)
        assert [r['nodeid'] for r in results] == ['t.py::a', 't.py::b']
        assert results[0]['measurements'][0]['value'] == 3.3
        assert results[1]['errorKind'] == 'bench'
        assert summary['passed'] == 1 and summary['failed'] == 1 and summary['total'] == 2
        assert summary['pytestExitStatus'] == 1

    def test_a_plain_script_gets_one_entry_named_after_it(self, tmp_path, results_validator):
        path = tmp_path / 'r'
        _write(path, {'kind': 'measurement', 'nodeid': None, 'name': 'v', 'value': 5,
                      'lo': None, 'hi': 4, 'unit': None, 'ok': False})
        results, summary = rr.read_results(str(path), 'rtd.py', 0)
        results_validator.validate(results)
        assert results[0]['nodeid'] == 'rtd.py'
        assert results[0]['outcome'] == 'failed' and results[0]['errorKind'] == 'assertion'
        assert summary['pytestExitStatus'] is None

    @pytest.mark.parametrize('exit_code, outcome, kind', [
        (0, 'passed', None), (1, 'failed', 'exception'), (12, 'failed', 'bench'), (None, 'error', 'exception'),
    ])
    def test_the_script_entry_follows_the_exit(self, tmp_path, exit_code, outcome, kind):
        path = tmp_path / 'r'
        _write(path, {'kind': 'check', 'nodeid': None, 'message': 'ok', 'ok': True})
        results, _ = rr.read_results(str(path), 'x.py', exit_code)
        assert (results[0]['outcome'], results[0]['errorKind']) == (outcome, kind)

    def test_a_test_that_never_reported_is_an_error(self, tmp_path):
        path = tmp_path / 'r'
        _write(path, {'kind': 'check', 'nodeid': 't.py::hang', 'message': '', 'ok': True})
        results, _ = rr.read_results(str(path), 'x', None)
        assert results[0]['outcome'] == 'error'

    def test_bounds_and_shapes(self, tmp_path, monkeypatch, results_validator):
        monkeypatch.setattr(rr, 'MAX_RESULTS', 3)
        path = tmp_path / 'r'
        lines = [{'kind': 'result', 'nodeid': f't::{i}', 'outcome': 'weird', 'errorKind': 'nope',
                  'durationS': -1, 'message': 'm' * 10000} for i in range(5)]
        lines += [{'kind': 'measurement', 'nodeid': 't::0', 'name': f'm{i}', 'value': i,
                   'ok': True} for i in range(100)]
        lines += [{'kind': 'measurement', 'nodeid': 't::0', 'name': 'bad', 'value': 'x', 'ok': True},
                  {'kind': 'result', 'nodeid': 'n' * 600, 'outcome': 'passed'}]
        _write(path, *lines)
        results, summary = rr.read_results(str(path), 'x', 0)
        results_validator.validate(results)
        assert len(results) == 3 and summary['total'] == 3
        assert results[0]['outcome'] == 'error' and results[0]['errorKind'] is None
        assert results[0]['durationS'] is None and len(results[0]['message']) == 4096
        assert len(results[0]['measurements']) == rr.MAX_ITEMS_PER_RESULT
