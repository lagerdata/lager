# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The lager.testing pytest plugin, run the way ``lager python --pytest`` runs it.

Each test writes a small suite to a tmp folder and runs pytest over it in a
subprocess with exactly the arguments the box uses
(``lager.python.executor.pytest_argv``), then checks the process exit code,
the results file and the JUnit report. A subprocess, not ``pytester``: the
plugin keeps per-session module state and installs a SIGALRM handler, and
neither should leak into this suite's own pytest process.
"""

import json
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET

import pytest

from lager.python import run_record as rr
from lager.python.executor import pytest_argv, JUNIT_FILENAME

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
BOX_DIR = os.path.join(REPO_ROOT, 'box')

pytestmark = pytest.mark.skipif(not hasattr(__import__('signal'), 'SIGALRM'),
                                reason='per-test timeouts need SIGALRM')


def run_suite(tmp_path, files, extra_args=()):
    suite = tmp_path / 'suite'
    suite.mkdir()
    for name, body in files.items():
        (suite / name).write_text(textwrap.dedent(body))
    out = tmp_path / 'out'
    out.mkdir()
    results = tmp_path / 'run.results'
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTEST_')}
    env.update({'PYTHONPATH': BOX_DIR, rr.RESULTS_ENV: str(results), 'LAGER_PROCESS_ID': 'job-1'})
    argv = [sys.executable, '-u'] + pytest_argv(str(suite), str(out)) + ['-c', os.devnull,
                                                                        '-p', 'no:timeout',
                                                                        *extra_args]
    proc = subprocess.run(argv, cwd=suite, env=env, capture_output=True, text=True, timeout=120)
    lines = ([json.loads(line) for line in results.read_text().splitlines()]
             if results.exists() else [])
    return proc, lines, out, str(results)


def by_node(lines):
    return {line['nodeid'].split('::')[-1]: line for line in lines if line['kind'] == 'result'}


def test_all_passed_exits_0_with_measurements_and_junit(tmp_path):
    proc, lines, out, path = run_suite(tmp_path, {'test_ok.py': '''
        from lager.testing import measure, check
        def test_rail():
            assert measure('vout', 3.3, lo=3.2, hi=3.4, unit='V')
            check(True, 'banner')
    '''})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    results = by_node(lines)
    assert results['test_rail']['outcome'] == 'passed'
    assert results['test_rail']['errorKind'] is None
    session = [line for line in lines if line['kind'] == 'session']
    assert session == [{'kind': 'session', 'pytestExitStatus': 0, 'reason': None, 'nodeid': None}]
    case = ET.parse(out / JUNIT_FILENAME).getroot().find('.//testcase')
    assert case is not None and case.get('name') == 'test_rail'

    entries, summary = rr.read_results(path, '.', proc.returncode)
    assert entries[0]['nodeid'] == 'test_ok.py::test_rail'
    assert entries[0]['measurements'][0]['name'] == 'vout'
    assert entries[0]['checks'] == [{'message': 'banner', 'ok': True}]
    assert summary['passed'] == 1 and summary['total'] == 1


def test_a_failed_measurement_fails_the_test_after_the_body_ran(tmp_path):
    proc, lines, _, path = run_suite(tmp_path, {'test_soft.py': '''
        from lager.testing import measure
        def test_two_readings():
            measure('first', 9, hi=1)
            measure('second', 0.5, hi=1)
    '''})
    assert proc.returncode == 1
    result = by_node(lines)['test_two_readings']
    assert result['outcome'] == 'failed' and result['errorKind'] == 'assertion'
    assert "measurement 'first' = 9 is outside" in result['message']
    entries, _ = rr.read_results(path, '.', 1)
    assert [m['ok'] for m in entries[0]['measurements']] == [False, True]


def test_a_bench_fault_exits_12_and_is_kept_apart(tmp_path):
    proc, lines, _, _ = run_suite(tmp_path, {'test_bench.py': '''
        from lager.exceptions import SupplyBackendError
        def test_assert():
            assert 1 == 2
        def test_supply():
            raise SupplyBackendError('no reply', device='psu1')
    '''})
    assert proc.returncode == 12, proc.stdout + proc.stderr
    results = by_node(lines)
    assert results['test_supply']['errorKind'] == 'bench'
    assert results['test_assert']['errorKind'] == 'assertion'


def test_an_ordinary_exception_is_failed_with_kind_exception(tmp_path):
    proc, lines, _, _ = run_suite(tmp_path, {'test_exc.py': '''
        def test_boom():
            raise KeyError('x')
    '''})
    assert proc.returncode == 1
    assert by_node(lines)['test_boom']['errorKind'] == 'exception'


def test_the_marker_timeout_interrupts_the_body_and_teardown_still_runs(tmp_path):
    marker_file = tmp_path / 'torn-down'
    proc, lines, _, _ = run_suite(tmp_path, {'test_slow.py': f'''
        import time, pytest
        @pytest.fixture
        def rail():
            yield
            open({str(marker_file)!r}, 'w').write('done')
        @pytest.mark.lager_timeout(0.5)
        def test_hangs(rail):
            time.sleep(30)
        def test_after():
            pass
    '''})
    assert proc.returncode == 1
    results = by_node(lines)
    assert results['test_hangs']['outcome'] == 'failed'
    assert results['test_hangs']['errorKind'] == 'timeout'
    assert results['test_hangs']['durationS'] < 10
    assert results['test_after']['outcome'] == 'passed'
    assert marker_file.read_text() == 'done'


def test_the_option_timeout_also_covers_setup(tmp_path):
    proc, lines, _, _ = run_suite(tmp_path, {'test_setup.py': '''
        import time, pytest
        @pytest.fixture
        def slow():
            time.sleep(30)
        def test_x(slow):
            pass
    '''}, extra_args=['--lager-test-timeout=0.5'])
    assert proc.returncode == 1
    result = by_node(lines)['test_x']
    assert result['outcome'] == 'error' and result['errorKind'] == 'timeout'


def test_skip_and_xfail_outcomes(tmp_path):
    proc, lines, _, path = run_suite(tmp_path, {'test_marks.py': '''
        import pytest
        @pytest.mark.skip(reason='no such bench')
        def test_skipped():
            pass
        @pytest.mark.xfail(reason='known')
        def test_xfail():
            assert False
        @pytest.mark.xfail(reason='known')
        def test_xpass():
            pass
    '''})
    assert proc.returncode == 0, proc.stdout
    results = by_node(lines)
    assert results['test_skipped']['outcome'] == 'skipped'
    assert 'no such bench' in results['test_skipped']['message']
    assert results['test_xfail']['outcome'] == 'xfailed'
    assert results['test_xpass']['outcome'] == 'xpassed'
    _, summary = rr.read_results(path, '.', 0)
    assert (summary['skipped'], summary['xfailed'], summary['xpassed']) == (1, 1, 1)


def test_no_tests_is_1_not_pytests_5(tmp_path):
    proc, _, _, path = run_suite(tmp_path, {'helpers.py': 'X = 1\n'})
    assert proc.returncode == 1
    entries, summary = rr.read_results(path, '.', 1)
    assert entries == [] and summary['pytestExitStatus'] == 5
    assert summary['reason'] == 'no tests collected'


def test_a_failed_setup_is_an_error(tmp_path):
    proc, lines, _, _ = run_suite(tmp_path, {'test_err.py': '''
        import pytest
        @pytest.fixture
        def broken():
            raise RuntimeError('fixture failed')
        def test_x(broken):
            pass
    '''})
    assert proc.returncode == 1
    result = by_node(lines)['test_x']
    assert result['outcome'] == 'error' and result['errorKind'] == 'exception'


def test_the_plugin_only_loads_when_asked(tmp_path):
    suite = tmp_path / 's'
    suite.mkdir()
    (suite / 'test_plain.py').write_text('def test_x():\n    assert 0\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTEST_')}
    env.update({'PYTHONPATH': BOX_DIR, rr.RESULTS_ENV: str(tmp_path / 'r')})
    proc = subprocess.run([sys.executable, '-m', 'pytest', '-c', os.devnull, '-p', 'no:cacheprovider',
                           '-p', 'no:timeout', str(suite)],
                          cwd=suite, env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 1
    assert not (tmp_path / 'r').exists()


def test_pytest_argv_puts_junit_in_the_output_folder():
    argv = pytest_argv('/m', '/out')
    assert argv[:4] == ['-m', 'pytest', '-p', 'lager.testing.plugin']
    assert '--junitxml=/out/junit.xml' in argv and argv[-1] == '/m'
    assert not any(a.startswith('--junitxml') for a in pytest_argv('/m', None))


# ------------------------------------------------- the executor's command ---

def _spawned_argv(monkeypatch, **kwargs):
    """The argv the executor would spawn for a job, captured at Popen."""
    import io
    import zipfile
    from lager.python import executor
    from lager.exec import quiesce

    seen = {}

    def fake_popen(argv, **popen_kwargs):
        seen['argv'] = argv
        seen['env'] = popen_kwargs['env']
        raise RuntimeError('stop here')

    monkeypatch.setattr(executor.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(executor, '_release_hardware_service_direct_usb_claims', lambda: None)
    monkeypatch.setattr(quiesce, 'wait_until_clear', lambda _s: (True, []))
    monkeypatch.setattr(executor.safe_state, 'any_declared', lambda *a: False)
    if kwargs.pop('module', False):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('test_a.py', 'def test_x(): pass\n')
        buf.seek(0)
        kwargs['module_zip'] = buf
    else:
        kwargs['script_file'] = io.BytesIO(b'def test_x(): pass\n')
    with pytest.raises(RuntimeError):
        executor.PythonExecutor().execute(timeout=5, env_vars=['LAGER_OUTPUT_DIR=/out/run1'],
                                          **kwargs)
    return seen['argv']


def test_a_pytest_folder_job_runs_pytest_over_the_folder(monkeypatch):
    argv = _spawned_argv(monkeypatch, module=True, runner='pytest', args=[b'-k', b'rail'])
    i = argv.index('-m')
    assert argv[i:i + 4] == ['-m', 'pytest', '-p', 'lager.testing.plugin']
    assert '--junitxml=/out/run1/junit.xml' in argv
    assert not argv[-3].endswith('main.py') and argv[-2:] == ['-k', 'rail']


def test_a_job_without_a_runner_is_unchanged(monkeypatch):
    argv = _spawned_argv(monkeypatch, module=True)
    assert 'pytest' not in argv and argv[-1].endswith('main.py')
