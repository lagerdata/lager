# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""`lager python --json` on an attached run: one summary object on stdout.

The script's own stdout and stderr go to stderr as they come, so stdout holds
exactly one JSON object a caller can parse: how the run ended, its per-test
results, the firmware on the DUT, and the safe state. A record the box cannot
send still gives the object, with those fields null. The process exit code is
the script's, unchanged. Net commands that run a script through the same code
print its stdout as their own, so they are not affected.
"""

from __future__ import annotations

import json
import os
import signal
import sys

import click
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, '..', '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from cli import output  # noqa: E402
from cli import run_record as crr  # noqa: E402

import cli.commands.development.python  # noqa: E402,F401
cli_python = sys.modules['cli.commands.development.python']


def frames(*parts, exit_code=None):
    out = b''
    for fileno, data in parts:
        out += f'{fileno} {len(data)} '.encode() + data
    if exit_code is not None:
        code = str(exit_code).encode()
        out += b'- ' + str(len(code)).encode() + b' ' + code
    return out


class FakeStream:
    status_code = 200
    headers = {'Lager-Output-Version': '1'}

    def __init__(self, body):
        self._body = body

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]


class FakeJSON:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


FIRMWARE = [{'net': 'debug1', 'state': 'flashed', 'sha256': 'a' * 64, 'fileName': 'app.hex'}]


class FakeSession:
    def __init__(self, body, record_status=200, extra=None):
        self.body = body
        self.record_status = record_status
        self.extra = extra or {}
        self.run_id = None
        self.record_fetches = 0

    def run_python(self, box, files, run_id=None):
        self.run_id = run_id
        return FakeStream(self.body)

    def kill_python(self, box, lager_process_id, sig=signal.SIGTERM):
        return FakeJSON(200, {})

    def get_run_record(self, box, run_id):
        self.record_fetches += 1
        record = {
            'runId': run_id, 'exit': {'code': 1, 'reason': 'exited'},
            'outputs': [], 'log': {},
            'results': [{'nodeid': 't.py::test_a', 'outcome': 'failed'}],
            'resultsSummary': {'passed': 0, 'failed': 1, 'total': 1},
            'dutState': {'firmware': FIRMWARE},
            'safeState': None,
        }
        record.update(self.extra)
        return FakeJSON(self.record_status, record)


class FakeObj:
    debug = False

    def __init__(self, session):
        self.session = session

    def get_session_for_box(self, box, box_name=None):
        return self.session


@pytest.fixture(autouse=True)
def _json_mode():
    output.reset_mode()
    yield
    output.reset_mode()


def run(tmp_path, monkeypatch, session, *, json_mode=True, json_summary=True, **kwargs):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('LAGER_CONFIG_FILE_DIR', str(tmp_path))
    if json_mode:
        output.set_mode('json')
    script = tmp_path / 't.py'
    script.write_text('print("hello")\n')
    ctx = click.Context(click.Command('python'), obj=FakeObj(session))
    args = dict(env=[], passenv=[], kill=False, download=False, allow_overwrite=False,
                signum='SIGTERM', timeout=0, detach=False, port=(), org=None, args=())
    args.update({k: kwargs.pop(k) for k in list(kwargs) if k in args})
    with ctx:
        with pytest.raises(SystemExit) as exc:
            cli_python.run_python_internal(ctx, str(script), '10.0.0.5', **args,
                                           extra_files=[], watch_stdin_resume=False,
                                           json_summary=json_summary, **kwargs)
    return exc.value.code


def test_stdout_is_one_summary_and_the_script_output_goes_to_stderr(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), (2, b'oops\n'), exit_code=1))
    assert run(tmp_path, monkeypatch, session) == 1
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 1
    summary = json.loads(lines[0])
    assert summary == {
        'run_id': session.run_id, 'box': '10.0.0.5', 'exit_code': 1, 'reason': 'exited',
        'results_summary': {'passed': 0, 'failed': 1, 'total': 1},
        'results': [{'nodeid': 't.py::test_a', 'outcome': 'failed'}],
        'firmware': FIRMWARE, 'safe_state': None, 'record': None, 'record_available': True,
    }
    assert 'hello\n' in err and 'oops\n' in err


def test_a_record_the_box_cannot_send_still_gives_the_summary(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0), record_status=404)
    assert run(tmp_path, monkeypatch, session, save_run_record=True, download=True) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary['exit_code'] == 0 and summary['reason'] == 'exited'
    assert summary['record_available'] is False
    assert summary['results'] is None and summary['firmware'] is None
    assert session.record_fetches == 1  # not asked for twice


def test_a_lost_stream_reads_as_disconnected(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n')), record_status=404)
    code = run(tmp_path, monkeypatch, session)
    assert code != 0
    summary = json.loads(capsys.readouterr().out)
    assert summary['exit_code'] == code and summary['reason'] == 'disconnected'


def test_with_download_the_saved_record_path_is_given(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0))
    run(tmp_path, monkeypatch, session, save_run_record=True, download=True)
    summary = json.loads(capsys.readouterr().out)
    assert summary['record'].endswith(crr.RECORD_SUFFIX)
    assert os.path.exists(summary['record'])
    assert session.record_fetches == 1


def test_firmware_at_end_appears_only_when_the_run_changed_it(tmp_path, monkeypatch, capsys):
    later = [dict(FIRMWARE[0], sha256='b' * 64)]
    session = FakeSession(frames(exit_code=0),
                          extra={'dutState': {'firmware': FIRMWARE, 'firmwareAtEnd': later}})
    run(tmp_path, monkeypatch, session)
    summary = json.loads(capsys.readouterr().out)
    assert summary['firmware_at_end'] == later


def test_the_bench_and_dut_uids_are_in_the_summary(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames(exit_code=0), extra={
        'identity': {'net': 'id', 'benchUid': '3f9a1c0b77e2', 'dutUid': None}})
    run(tmp_path, monkeypatch, session)
    summary = json.loads(capsys.readouterr().out)
    assert summary['bench_uid'] == '3f9a1c0b77e2' and summary['dut_uid'] is None


def test_a_box_without_ids_leaves_them_out(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames(exit_code=0))
    run(tmp_path, monkeypatch, session)
    summary = json.loads(capsys.readouterr().out)
    assert 'bench_uid' not in summary and 'dut_uid' not in summary


def test_text_mode_is_unchanged(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0))
    assert run(tmp_path, monkeypatch, session, json_mode=False) == 0
    out, _err = capsys.readouterr()
    assert out == 'hello\n'
    assert session.record_fetches == 0


def test_a_net_command_in_json_mode_keeps_the_script_stdout(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'{"value": 1}\n'), exit_code=0))
    run(tmp_path, monkeypatch, session, json_summary=False)
    assert capsys.readouterr().out == '{"value": 1}\n'
    assert session.record_fetches == 0


def test_the_script_output_passes_the_json_stderr_backstop(tmp_path, monkeypatch, capsys):
    # The backstop would hold each plain line to the end and wrap it in JSON.
    session = FakeSession(frames((1, b'hello\n'), exit_code=0))
    with output.json_stderr_backstop():
        run(tmp_path, monkeypatch, session)
    err = capsys.readouterr().err
    assert 'hello\n' in err and '"warning"' not in err


def test_the_flag_is_on_the_command():
    from click.testing import CliRunner
    result = CliRunner().invoke(cli_python.python, ['--help'], terminal_width=200)
    assert '--json' in result.output


class TestSummaryBuilder:
    def test_no_record(self):
        s = crr.summary(None, run_id='r', box='b', exit_code=124)
        assert s['reason'] == 'timeout' and s['run_id'] == 'r' and s['record_available'] is False

    def test_a_record_that_is_not_an_object_counts_as_none(self):
        assert crr.summary(['x'], run_id='r', box='b', exit_code=0)['record_available'] is False
