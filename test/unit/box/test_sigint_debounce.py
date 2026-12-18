# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The SIGINT debounce a `lager python` script starts with.

GNU timeout passes a SIGINT on to the script's pid and then to its process
group, so the script gets it twice. When the second lands after the first
was raised, it raises again inside the script's ``finally``.
box/lager/python/site/sitecustomize.py makes a repeat within one second do
nothing; the executor switches it on (``_with_sigint_debounce``).

The second SIGINT is sent by the script itself, from inside its ``finally``:
that is the case that cuts a teardown short, made to happen every time
rather than when the timing allows.

The tests at the bottom run a real job through the python-execution service
and need GNU timeout at /usr/bin/timeout, the box path; CI provides it.
"""
import io
import os
import signal
import subprocess
import sys
import textwrap
import threading
import uuid
from http.server import ThreadingHTTPServer

import pytest
import requests

from lager import safe_state
from lager.python import executor
from lager.python import run_record as rr
from lager.python.service import PythonServiceHandler
from cli import run_record as client_rr
from cli.core.utils import StreamDatatypes, stream_python_output

SITE_DIR = executor.SIGINT_DEBOUNCE_SITE_DIR
FLAG = executor.SIGINT_DEBOUNCE_FLAG

# Interrupted once, then interrupted again from inside its own teardown.
SECOND_INTERRUPT_IN_FINALLY = textwrap.dedent('''
    import os, signal, sys, time
    mark = sys.argv[1]
    try:
        try:
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(30)
        finally:
            os.kill(os.getpid(), signal.SIGINT)
            for _ in range(20):
                time.sleep(0.01)
            open(mark, "w").write("done")
    except KeyboardInterrupt:
        sys.exit(130)
''')


def _python(code_or_path, *args, env_extra=None, flag='1', pythonpath=None,
            preexec_fn=None, timeout=60):
    env = {k: v for k, v in os.environ.items()
           if k not in (FLAG, 'PYTHONPATH')}
    env['PYTHONPATH'] = pythonpath if pythonpath is not None else SITE_DIR
    if flag is not None:
        env[FLAG] = flag
    env.update(env_extra or {})
    argv = [sys.executable]
    argv += [str(code_or_path)] if os.path.exists(str(code_or_path)) else ['-c', code_or_path]
    return subprocess.run(argv + [str(a) for a in args], env=env, capture_output=True,
                          text=True, timeout=timeout, preexec_fn=preexec_fn)


def _teardown(tmp_path, **kw):
    script = tmp_path / 'job.py'
    script.write_text(SECOND_INTERRUPT_IN_FINALLY)
    mark = tmp_path / 'mark'
    proc = _python(script, mark, **kw)
    return proc, (mark.read_text() if mark.exists() else None)


def test_a_second_interrupt_cut_the_teardown_short_without_it(tmp_path):
    """The defect, so the test below is known to test something."""
    proc, mark = _teardown(tmp_path, flag=None)
    assert mark is None, proc.stderr
    assert proc.returncode == 130


def test_a_second_interrupt_no_longer_cuts_the_teardown_short(tmp_path):
    proc, mark = _teardown(tmp_path)
    assert mark == 'done', proc.stderr
    assert proc.returncode == 130


def test_an_interrupt_after_the_window_still_raises():
    proc = _python(textwrap.dedent('''
        import signal, time
        h = signal.getsignal(signal.SIGINT)
        def fire():
            try:
                h(signal.SIGINT, None)
                return "ignored"
            except KeyboardInterrupt:
                return "raised"
        first, repeat = fire(), fire()
        time.sleep(1.2)
        print(first, repeat, fire())
    '''))
    assert proc.stdout.split() == ['raised', 'ignored', 'raised'], proc.stderr


def test_the_window_is_one_second():
    proc = _python(textwrap.dedent(f'''
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "s", {os.path.join(SITE_DIR, "sitecustomize.py")!r})
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        print(m.WINDOW_S)
    '''), flag=None, pythonpath='')
    assert proc.stdout.strip() == '1.0', proc.stderr


def test_it_is_bound_as_the_default_handler():
    proc = _python('import signal; h = signal.getsignal(signal.SIGINT); '
                   'print(h is signal.default_int_handler, h.__module__)')
    assert proc.stdout.split() == ['True', 'sitecustomize'], proc.stderr


@pytest.mark.skipif(sys.version_info < (3, 11),
                    reason='asyncio.run installs its own SIGINT handling from 3.11')
def test_asyncio_run_still_takes_over_ctrl_c():
    """asyncio.run installs its own SIGINT handling only when the current
    handler is signal.default_int_handler; a plain replacement would turn
    that off without a word."""
    proc = _python(textwrap.dedent('''
        import asyncio, signal
        ours = signal.getsignal(signal.SIGINT)
        async def main():
            return signal.getsignal(signal.SIGINT) is not ours
        print(asyncio.run(main()), signal.getsignal(signal.SIGINT) is ours)
    '''))
    assert proc.stdout.split() == ['True', 'True'], proc.stderr


def test_without_the_flag_nothing_changes():
    proc = _python('import signal; print(signal.default_int_handler.__module__)', flag=None)
    assert proc.stdout.strip() == '_signal', proc.stderr


def test_the_flag_set_to_zero_turns_it_off():
    proc = _python('import signal; print(signal.default_int_handler.__module__)', flag='0')
    assert proc.stdout.strip() == '_signal', proc.stderr


def test_an_ignored_sigint_stays_ignored():
    proc = _python('import signal; print(signal.getsignal(signal.SIGINT) is signal.SIG_IGN)',
                   preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
    assert proc.stdout.strip() == 'True', proc.stderr


def test_the_flag_is_read_once_so_children_keep_the_default():
    proc = _python(textwrap.dedent('''
        import os, subprocess, sys
        child = subprocess.run([sys.executable, "-c",
            "import signal; print(signal.default_int_handler.__module__)"],
            capture_output=True, text=True).stdout.strip()
        print(os.environ.get("LAGER_SIGINT_DEBOUNCE"), child)
    '''))
    assert proc.stdout.split() == ['None', '_signal'], proc.stderr


def test_the_site_dir_leaves_the_path(tmp_path):
    proc = _python(f'import sys; print({SITE_DIR!r} in sys.path)')
    assert proc.stdout.strip() == 'False', proc.stderr


def test_the_next_sitecustomize_still_runs(tmp_path):
    """The hostlink one on a macOS box sits later on the same PYTHONPATH."""
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'sitecustomize.py').write_text(
        'import os\nopen(os.environ["CHAIN_MARK"], "w").write(__name__)\n')
    mark = tmp_path / 'chained'
    proc = _python('import signal; print(signal.default_int_handler.__module__)',
                   pythonpath=SITE_DIR + os.pathsep + str(other),
                   env_extra={'CHAIN_MARK': str(mark)})
    assert proc.stdout.strip() == 'sitecustomize', proc.stderr
    assert mark.exists(), proc.stderr


def test_the_next_sitecustomize_runs_without_the_flag_too(tmp_path):
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'sitecustomize.py').write_text(
        'import os\nopen(os.environ["CHAIN_MARK"], "w").write("x")\n')
    mark = tmp_path / 'chained'
    _python('pass', flag=None, pythonpath=SITE_DIR + os.pathsep + str(other),
            env_extra={'CHAIN_MARK': str(mark)})
    assert mark.exists()


def test_startup_imports_nothing_else():
    """Every script pays for this at startup; keep it to the module itself."""
    code = 'import sys; print(" ".join(sorted(sys.modules)))'
    without = set(_python(code, flag=None, pythonpath='').stdout.split())
    with_it = set(_python(code).stdout.split())
    assert with_it - without == {'sitecustomize'}


# The executor side.

def test_the_executor_puts_the_site_dir_first():
    env = executor._with_sigint_debounce({'PYTHONPATH': '/app/lager', 'X': '1'})
    assert env['PYTHONPATH'] == SITE_DIR + os.pathsep + '/app/lager'
    assert env[FLAG] == '1'
    assert env['X'] == '1'


def test_the_executor_handles_no_pythonpath():
    env = executor._with_sigint_debounce({})
    assert env['PYTHONPATH'] == SITE_DIR
    assert env[FLAG] == '1'


def test_a_job_can_opt_out():
    env = executor._with_sigint_debounce({FLAG: '0'})
    assert env[FLAG] == '0'


def test_the_executor_does_not_mutate_its_input():
    source = {'PYTHONPATH': '/a'}
    executor._with_sigint_debounce(source)
    assert source == {'PYTHONPATH': '/a'}


def test_the_site_dir_ships_with_the_executor():
    assert os.path.isfile(os.path.join(SITE_DIR, 'sitecustomize.py'))


# A real job through the python-execution service.

needs_timeout = pytest.mark.skipif(
    not os.path.exists('/usr/bin/timeout'),
    reason='needs GNU timeout at /usr/bin/timeout (the box path)',
)

JOB = b'''
import os, signal, sys, time
print(signal.default_int_handler.__module__, os.environ.get("LAGER_SIGINT_DEBOUNCE"), flush=True)
try:
    time.sleep(60)
finally:
    # A late repeat of the deadline's SIGINT, as GNU timeout sometimes delivers.
    os.kill(os.getpid(), signal.SIGINT)
    time.sleep(0.2)
    print("teardown done", flush=True)
'''


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(safe_state, 'SAVED_NETS_PATH', str(tmp_path / 'no_nets.json'))
    monkeypatch.setattr(executor, 'SCRIPT_PYTHON', sys.executable)
    monkeypatch.setenv(rr.ROOT_ENV, str(tmp_path / 'records'))
    monkeypatch.setenv(rr.OUTPUT_ROOT_ENV, str(tmp_path / 'lager-output' / 'runs'))
    server = ThreadingHTTPServer(('127.0.0.1', 0), PythonServiceHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_address[1]}'
    server.shutdown()
    server.server_close()


def _job(base, *extra_env):
    run_id = str(uuid.uuid4())
    resp = requests.post(f'{base}/python', files=[
        ('stdout_is_stderr', 'false'),
        ('detach', '0'),
        ('timeout', '2'),
        ('env', f'LAGER_PROCESS_ID={run_id}'),
        *[('env', e) for e in extra_env],
        ('script', ('job.py', io.BytesIO(JOB), 'application/octet-stream')),
    ], stream=True, timeout=(5, 120),
        headers={'Connection': 'close', client_rr.RUN_ID_HEADER: run_id})
    assert resp.status_code == 200, resp.text
    exit_code, stdout = None, b''
    for datatype, content in stream_python_output(resp):
        if datatype == StreamDatatypes.EXIT:
            exit_code = content
        elif datatype == StreamDatatypes.STDOUT:
            stdout += content
    return exit_code, stdout.decode()


@needs_timeout
def test_a_job_starts_with_it_and_its_teardown_survives_a_repeat(service):
    exit_code, stdout = _job(service)
    lines = stdout.splitlines()
    assert lines[0] == 'sitecustomize None', stdout
    assert 'teardown done' in lines, stdout
    assert exit_code == 124


@needs_timeout
def test_a_job_that_opts_out_gets_the_interpreter_handler(service):
    exit_code, stdout = _job(service, f'{FLAG}=0')
    lines = stdout.splitlines()
    assert lines[0] == '_signal None', stdout  # the flag is read once, whatever it says
    assert 'teardown done' not in lines, stdout
    assert exit_code == 124
