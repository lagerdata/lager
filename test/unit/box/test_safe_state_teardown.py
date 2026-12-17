# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""A job drives a supply on, ends each way it can, and the box turns it off.

Through the real python-execution service over HTTP, against the simulated
supply in test/framework/fake_scpi_supply.py. The script under test switches
the supply's output on over its own socket -- the way a test script drives an
instrument in-process, invisible to the box -- and then ends: normally, by an
uncaught exception, by --timeout (with and without honouring the interrupt),
by --kill, or by its client going away. After each, the supply's output must
be off and the run record must say the restore happened.

The restore itself is run in-process (``executor.restore_safe_state``) with an
executor that speaks SCPI to the same simulated supply. On a box it is a POST
to :9000, which this service does not run; the routes and the default
executors are covered in test_safe_state.py.

Needs GNU timeout at /usr/bin/timeout, the box path, like
test_run_record_e2e.py. CI provides it (.github/actions/gnu-timeout).
"""

import io
import json
import os
import socket
import sys
import threading
import time
import types
import uuid
from http.server import ThreadingHTTPServer

import jsonschema
import pytest
import requests

from lager import safe_state
from lager.python import executor
from lager.python import run_record as rr
from lager.python.service import PythonServiceHandler

from cli import run_record as client_rr
from cli.core.utils import StreamDatatypes, normalize_exit_code, stream_python_output
from test.framework.fake_scpi_supply import FakeSupplyServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
SCHEMA_PATH = os.path.join(REPO_ROOT, 'docs', 'reference', 'run-record.v1.schema.json')

pytestmark = pytest.mark.skipif(
    not os.path.exists('/usr/bin/timeout'),
    reason='needs GNU timeout at /usr/bin/timeout (the box path)',
)

# Switches the supply on, says so, then ends the way MODE says.
SCRIPT = b'''
import os, signal, socket, sys, time
mode = os.environ["MODE"]
if mode == "stubborn":
    # A script whose teardown never runs: it ignores the interrupt, so only
    # SIGKILL ends it, and no finally of its own could switch the rail off.
    # First thing, so a deadline cannot land before it is in place.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
s = socket.create_connection(("127.0.0.1", int(os.environ["FAKE_SUPPLY_PORT"])))
s.sendall(b"OUTPut CH1,ON\\n")
s.sendall(b"SYSTem:STATus?\\n")
s.makefile("rb").readline()  # the ON has been applied once this answers
started = os.environ.get("STARTED_FILE")
if started:
    open(started, "w").write(repr(time.time()))
sys.stdout.write("on\\n"); sys.stdout.flush()
if mode == "exit":
    sys.exit(0)
if mode == "raise":
    raise RuntimeError("the DUT did not answer")
time.sleep(60)
'''


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """The simulated supply, a saved net declaring it off, the service."""
    supply = FakeSupplyServer()
    threading.Thread(target=supply.serve_forever, daemon=True).start()

    nets_path = tmp_path / 'saved_nets.json'
    nets_path.write_text(json.dumps([{
        'name': 'VDD', 'role': 'power-supply', 'instrument': 'Siglent_SPD1168X',
        'address': supply.visa_address, 'channel': 1, 'safe_state': 'off',
    }]))
    monkeypatch.setattr(safe_state, 'SAVED_NETS_PATH', str(nets_path))

    restores = []

    def off(name):
        with socket.create_connection(('127.0.0.1', supply.port), timeout=5) as s:
            s.sendall(b'OUTPut CH1,OFF\n')
            s.sendall(b'SYSTem:STATus?\n')
            s.makefile('rb').readline()

    executors = {('power-supply', 'off'): off}

    def restore(job):
        report = safe_state.apply(reason='job-end', job=job, executors=bench_state['executors'])
        restores.append((time.time(), job, report))
        return report

    bench_state = {'executors': executors}
    monkeypatch.setattr(executor, 'restore_safe_state', restore)
    monkeypatch.setattr(executor, 'SCRIPT_PYTHON', sys.executable)
    monkeypatch.setenv(rr.ROOT_ENV, str(tmp_path / 'records'))
    monkeypatch.setenv(rr.OUTPUT_ROOT_ENV, str(tmp_path / 'lager-output' / 'runs'))

    server = ThreadingHTTPServer(('127.0.0.1', 0), PythonServiceHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    yield types.SimpleNamespace(
        base=f'http://127.0.0.1:{server.server_address[1]}',
        root=str(tmp_path / 'records'),
        state=supply.state,
        port=supply.port,
        tmp=tmp_path,
        restores=restores,
        executors=bench_state,
        nets_path=nets_path,
    )
    server.shutdown()
    server.server_close()
    supply.shutdown()
    supply.server_close()


@pytest.fixture(scope='module')
def validator():
    with open(SCHEMA_PATH) as f:
        return jsonschema.Draft202012Validator(json.load(f))


def post(bench, mode, run_id, *, timeout=0, detach=False, extra_env=(), stream=True):
    post_data = [
        ('stdout_is_stderr', 'false'),
        ('detach', '1' if detach else '0'),
        ('timeout', str(timeout)),
        ('env', f'LAGER_PROCESS_ID={run_id}'),
        ('env', f'FAKE_SUPPLY_PORT={bench.port}'),
        ('env', f'MODE={mode}'),
        *[('env', e) for e in extra_env],
        ('script', ('job.py', io.BytesIO(SCRIPT), 'application/octet-stream')),
    ]
    return requests.post(f'{bench.base}/python', files=post_data, stream=stream,
                         timeout=(5, 120),
                         headers={'Connection': 'close', client_rr.RUN_ID_HEADER: run_id})


def run(bench, mode, **kw):
    """Run a job attached to the end. Returns (run_id, exit code, stderr)."""
    run_id = str(uuid.uuid4())
    resp = post(bench, mode, run_id, **kw)
    assert resp.status_code == 200, resp.text
    exit_code, stderr = None, b''
    for datatype, content in stream_python_output(resp):
        if datatype == StreamDatatypes.EXIT:
            exit_code = content
        elif datatype == StreamDatatypes.STDERR:
            stderr += content
    return run_id, exit_code, stderr


def wait_until(predicate, timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def wait_final(root, run_id, timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status, record = rr.load_final(run_id, root=root, wait_s=0)
        if status == 200:
            return record
        time.sleep(0.1)
    raise AssertionError(f'no final record for {run_id}')


def assert_restored(bench, run_id, validator):
    assert wait_until(lambda: not bench.state.output_on), 'the supply was left on'
    record = wait_final(bench.root, run_id)
    validator.validate(record)
    report = record['safeState']
    assert report['ok'] is True, report
    assert report['job'] == run_id
    assert [(n['name'], n['target'], n['ok']) for n in report['nets']] == [('VDD', 'off', True)]
    return record


def start_and_see_it_on(bench, mode, run_id, **kw):
    resp = post(bench, mode, run_id, **kw)
    assert resp.status_code == 200
    chunks = resp.iter_content(chunk_size=1)
    seen = b''
    while b'on' not in seen:
        seen += bytes(next(chunks))
    assert bench.state.output_on, 'the script did not switch the supply on'
    return resp, chunks


# --------------------------------------------------------------------------- #
# Each way a job can end                                                      #
# --------------------------------------------------------------------------- #

def test_normal_exit(bench, validator):
    run_id, code, _ = run(bench, 'exit')
    assert code == 0
    assert_restored(bench, run_id, validator)


def test_uncaught_exception(bench, validator):
    run_id, code, _ = run(bench, 'raise')
    assert code == 1
    assert_restored(bench, run_id, validator)


def test_timeout(bench, validator):
    run_id, code, _ = run(bench, 'sleep', timeout=1)
    assert code == 124, 'exit 124 must keep meaning timeout'
    record = assert_restored(bench, run_id, validator)
    assert record['exit']['reason'] == 'timeout'


def test_timeout_of_a_script_that_ignores_the_interrupt(bench, validator):
    # No teardown of its own ever runs; the box's restore is all there is.
    run_id, code, _ = run(bench, 'stubborn', timeout=1)
    assert normalize_exit_code(code) == 137  # the box reports -9; the CLI shows 137
    assert_restored(bench, run_id, validator)


def test_kill(bench, validator):
    run_id = str(uuid.uuid4())
    _resp, chunks = start_and_see_it_on(bench, 'sleep', run_id)
    kill = requests.post(f'{bench.base}/python/kill',
                         json={'lager_process_id': run_id, 'signal': 15},
                         headers={client_rr.RUN_ID_HEADER: run_id}, timeout=(5, 30))
    assert kill.status_code == 200
    for _ in chunks:
        pass
    record = assert_restored(bench, run_id, validator)
    assert record['exit']['reason'] == 'cancelled'


def test_client_goes_away(bench, validator):
    run_id = str(uuid.uuid4())
    resp, _chunks = start_and_see_it_on(bench, 'sleep', run_id)
    resp.raw._fp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    resp.close()
    record = assert_restored(bench, run_id, validator)
    assert record['exit']['reason'] == 'disconnected'


def test_detached_job(bench, validator):
    run_id = str(uuid.uuid4())
    resp = post(bench, 'exit', run_id, detach=True, stream=False)
    assert resp.status_code == 200
    assert resp.json()['status'] == 'detached'
    assert_restored(bench, run_id, validator)


# --------------------------------------------------------------------------- #
# What surrounds the restore                                                  #
# --------------------------------------------------------------------------- #

def test_a_failed_restore_is_reported_and_leaves_the_exit_code_alone(bench, validator):
    def broken(name):
        raise OSError('supply did not answer')
    bench.executors['executors'] = {('power-supply', 'off'): broken}
    run_id, code, stderr = run(bench, 'exit')
    assert code == 0
    assert b'safe state not restored on VDD' in stderr
    record = wait_final(bench.root, run_id)
    validator.validate(record)
    assert record['safeState']['ok'] is False
    assert 'did not answer' in record['safeState']['nets'][0]['error']


def test_the_next_job_waits_for_the_restore(bench, validator):
    """A client that went away leaves the restore running with nobody
    watching; the next job must not start driving the bench under it."""
    real_off = bench.executors['executors'][('power-supply', 'off')]

    def slow_off(name):
        time.sleep(1.5)
        real_off(name)
    bench.executors['executors'] = {('power-supply', 'off'): slow_off}

    first = str(uuid.uuid4())
    resp, _ = start_and_see_it_on(bench, 'sleep', first)
    resp.raw._fp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    resp.close()
    # The first job is gone and its restore is in its 1.5s sleep when this
    # one asks to start.
    assert wait_until(lambda: not _alive(first))
    started_file = bench.tmp / 'started'
    run(bench, 'exit', extra_env=[f'STARTED_FILE={started_file}'])
    second_started = float(started_file.read_text())
    first_restored = next(t for t, job, _ in bench.restores if job == first)
    assert second_started >= first_restored, (
        'the second job started while the first job\'s restore was still running')


def _alive(run_id):
    return bool(executor._scan_lager_pids(f'LAGER_PROCESS_ID={run_id}'.encode()))


def test_a_restore_is_deferred_while_another_job_runs(bench, validator):
    """Restoring every declared net under a job still using them would cut its
    power. The last job to end restores the bench."""
    long_job = str(uuid.uuid4())
    resp = post(bench, 'sleep', long_job, detach=True, stream=False)
    assert resp.status_code == 200
    assert wait_until(lambda: bench.state.output_on and _alive(long_job))

    short_job, code, _ = run(bench, 'exit')
    assert code == 0
    short = wait_final(bench.root, short_job)
    validator.validate(short)
    assert short['safeState']['skipped'].startswith('deferred')
    assert bench.state.output_on, 'the supply was switched off under a running job'

    requests.post(f'{bench.base}/python/kill',
                  json={'lager_process_id': long_job, 'signal': 15},
                  headers={client_rr.RUN_ID_HEADER: long_job}, timeout=(5, 30))
    assert_restored(bench, long_job, validator)


def test_nothing_declared_means_no_restore_and_no_record_field(bench):
    bench.nets_path.write_text(json.dumps([{
        'name': 'VDD', 'role': 'power-supply', 'instrument': 'Siglent_SPD1168X'}]))
    run_id, code, _ = run(bench, 'exit')
    assert code == 0
    record = wait_final(bench.root, run_id)
    assert 'safeState' not in record
    assert bench.restores == []
    assert bench.state.output_on, 'a net with no safe_state was touched'
