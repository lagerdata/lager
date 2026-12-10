# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The client's half of the run record (cli/run_record.py) and its wiring.

What the client asserts is unverified, but it still has to be right, because
a consumer uses it to map the box's hashes back to a repository: a wrong
repoPath makes an honest run fail its integrity check. And the client is the
party that tells the user when what they received does not match what the box
recorded, which is only worth anything if the comparison is exact.

The `lager python` tests drive run_python_internal against a fake session, so
they cover the real control flow (stream, exit, download, record) without a
box.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import zipfile

import click
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, '..', '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from cli import run_record as crr  # noqa: E402
from cli.core.utils import zip_dir  # noqa: E402

import cli.commands.development.python  # noqa: E402,F401
cli_python = sys.modules['cli.commands.development.python']


def sha(data):
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------- helpers ---

class TestRedactArgv:
    def test_env_values_are_redacted_and_names_kept(self):
        argv = ['/home/me/.venv/bin/lager', 'python', 't.py', '--env', 'TOKEN=abc',
                '--env=KEY=v=w', '--passenv', 'HOME', '--label', 'execution=1']
        assert crr.redact_argv(argv) == [
            'lager', 'python', 't.py', '--env', 'TOKEN=<redacted>',
            '--env=KEY=<redacted>', '--passenv', 'HOME', '--label', 'execution=1']


class TestLabels:
    def test_parsed(self):
        assert crr.parse_labels(['execution=EX-1', 'suite=rtd/v2', 'empty=']) == {
            'execution': 'EX-1', 'suite': 'rtd/v2', 'empty': ''}

    @pytest.mark.parametrize('bad', ['noequals', '=v', 'bad key=v', '-x=v'])
    def test_rejected(self, bad):
        with pytest.raises(click.BadParameter):
            crr.parse_labels([bad])

    def test_capped(self):
        with pytest.raises(click.BadParameter):
            crr.parse_labels([f'k{i}=v' for i in range(crr.MAX_LABELS + 1)])

    def test_key_with_trailing_newline_rejected(self):
        # `$` matches before a final newline; the box's key pattern ends in
        # `\Z` and drops such a key, so the CLI must refuse it up front.
        with pytest.raises(click.BadParameter):
            crr.parse_labels(['suite\n=v'])


class TestLogHasher:
    def test_frames_hash_as_the_box_writes_them(self):
        hasher = crr.LogHasher()
        hasher(1, b'hello\n')
        hasher(2, b'')            # empty frames are not part of the log
        hasher(3, b'1 2 {}')
        expected = b'1 6 hello\n' + b'3 6 1 2 {}'
        assert hasher.sha256 == sha(expected)
        assert hasher.size == len(expected)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'firmware-mono'
    (root / 'xl' / 'tests' / 'data').mkdir(parents=True)
    (root / 'xl' / 'tests' / 'rtd.py').write_bytes(b'print("rtd")\n')
    (root / 'xl' / 'tests' / 'data' / 'calibration.csv').write_bytes(b'1,2\n')
    (root / 'xl' / 'lib').mkdir()
    (root / 'xl' / 'lib' / 'helper.py').write_bytes(b'X = 1\n')
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
    for cmd in (['init', '-q'], ['add', '.'], ['commit', '-qm', 'init']):
        subprocess.run(['git', *cmd], cwd=root, check=True, env=env)
    return root


class TestGitAndFiles:
    def test_git_context(self, repo):
        git, toplevel = crr.git_context(str(repo / 'xl' / 'tests' / 'rtd.py'))
        assert len(git['commit']) == 40 and git['dirty'] is False
        assert toplevel == os.path.realpath(repo)
        (repo / 'xl' / 'tests' / 'rtd.py').write_bytes(b'changed\n')
        assert crr.git_context(str(repo / 'xl' / 'tests' / 'rtd.py'))[0]['dirty'] is True

    def test_outside_a_repo(self, tmp_path):
        (tmp_path / 'loose.py').write_text('x')
        assert crr.git_context(str(tmp_path / 'loose.py')) == (None, None)

    def test_module_files_map_back_to_the_repo(self, repo, tmp_path):
        """The single-file-plus-extras shape: the runnable is renamed main.py
        and extras land at the zip root, so archive paths alone say nothing
        about where the files live. repoPath has to."""
        stage = tmp_path / 'stage'
        stage.mkdir()
        (stage / 'main.py').write_bytes((repo / 'xl' / 'tests' / 'rtd.py').read_bytes())
        manifest = {}
        zipped = bytes(zip_dir(str(stage), [str(repo / 'xl' / 'tests' / 'data' / 'calibration.csv')],
                               include_dirs={'lib': str(repo / 'xl' / 'lib')}, manifest=manifest))
        manifest['main.py'] = str(repo / 'xl' / 'tests' / 'rtd.py')
        _, toplevel = crr.git_context(str(repo / 'xl' / 'tests' / 'rtd.py'))
        files = crr.client_files(module_bytes=zipped, manifest=manifest, toplevel=toplevel)
        assert [(f['path'], f['repoPath']) for f in files] == [
            ('calibration.csv', 'xl/tests/data/calibration.csv'),
            ('lib/helper.py', 'xl/lib/helper.py'),
            ('main.py', 'xl/tests/rtd.py'),
        ]
        assert files[2]['sha256'] == sha(b'print("rtd")\n')

    def test_client_field_carries_the_repo_root(self, repo):
        runnable = str(repo / 'xl' / 'tests' / 'rtd.py')
        git, toplevel = crr.git_context(runnable)
        field = json.loads(crr.build_client_field(
            runnable=runnable, argv=['lager', 'python'], passenv=['HOME'],
            labels={'execution': '1'}, files=[], git=git, toplevel=toplevel))
        assert 'downloads' not in field
        assert field['repoRelativeRoot'] == 'xl/tests'
        assert field['git'] == git
        assert field['passenv'] == ['HOME'] and field['labels'] == {'execution': '1'}


class TestCheck:
    def record(self, log=b'1 2 hi', outputs=()):
        return {'log': {'sha256': sha(log), 'size': len(log)},
                'outputs': [{'name': n, 'sha256': sha(d), 'size': len(d)} for n, d in outputs]}

    def test_agreement(self, tmp_path):
        local = tmp_path / 'out.csv'
        local.write_bytes(b'data')
        hasher = crr.LogHasher()
        hasher(1, b'hi')
        record = self.record(outputs=[('/tmp/lager-output/out.csv', b'data')])
        assert crr.check(record, hasher, {'/tmp/lager-output/out.csv': str(local)}) == []

    def test_incomplete_output_is_reported(self):
        hasher = crr.LogHasher()
        assert 'does not match the log' in crr.check(self.record(), hasher, {})[0]

    def test_changed_download_is_reported(self, tmp_path):
        local = tmp_path / 'out.csv'
        local.write_bytes(b'tampered')
        record = self.record(outputs=[('/tmp/lager-output/out.csv', b'data')])
        hasher = crr.LogHasher()
        hasher(1, b'hi')
        assert 'does not match the hash' in crr.check(
            record, hasher, {'/tmp/lager-output/out.csv': str(local)})[0]


# ------------------------------------------------------------ lager python ---

@pytest.fixture(autouse=True)
def _restore_dispositions():
    saved = {sig: signal.getsignal(sig) for sig in cli_python._STOP_SIGNALS}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def frames(*parts, exit_code=None):
    out = b''.join(f'{n} {len(d)} '.encode() + d for n, d in parts)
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


class FakeDownload:
    def __init__(self, content):
        self.status_code = 200 if content is not None else 404
        self.content = content or b''
        self.text = ''

    def json(self):
        return {'error': 'File not found'}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    """A box whose run wrote ``outputs``: {path below the run's output folder: bytes}."""

    def __init__(self, body, record_status=200, outputs=None, served=None, names=None):
        self.body = body
        self.record_status = record_status
        self.outputs = outputs or {}
        self.served = served  # what the download endpoint returns, if not the outputs
        self.names = names    # record output names, if not the outputs' box paths
        self.posted = None
        self.run_id = None
        self.fetched = []

    def box_path(self, relative):
        return f'/tmp/lager-output/runs/{self.run_id}/{relative}'

    def download_file(self, box, filename):
        self.fetched.append(filename)
        files = self.served if self.served is not None else {
            self.box_path(k): v for k, v in self.outputs.items()}
        return FakeDownload(files.get(filename))

    def run_python(self, box, files, run_id=None):
        self.posted = files
        self.run_id = run_id
        return FakeStream(self.body)

    def kill_python(self, box, lager_process_id, sig=signal.SIGTERM):
        return FakeJSON(200, {})

    def get_run_record(self, box, run_id):
        hasher = crr.LogHasher()
        hasher(1, b'hello\n')
        names = self.names or [self.box_path(k) for k in self.outputs]
        outputs = [{'name': n, 'size': len(self.outputs.get(n.rsplit('/', 1)[-1], b'')),
                    'sha256': sha(self.outputs.get(n.split(f'/{run_id}/', 1)[-1], b'')), 'retained': False}
                   for n in names]
        return FakeJSON(self.record_status, {
            'runId': run_id, 'log': {'sha256': hasher.sha256, 'size': hasher.size},
            'outputs': outputs, 'exit': {'code': 0, 'reason': 'exited'}})


class FakeObj:
    debug = False

    def __init__(self, session):
        self.session = session

    def get_session_for_box(self, box, box_name=None):
        return self.session


def run(tmp_path, monkeypatch, session, **kwargs):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('LAGER_CONFIG_FILE_DIR', str(tmp_path))
    script = tmp_path / 't.py'
    script.write_text('print("hello")\n')
    ctx = click.Context(click.Command('python'), obj=FakeObj(session))
    defaults = dict(env=[], passenv=[], kill=False, download=True, allow_overwrite=False,
                    signum='SIGTERM', timeout=0, detach=False, port=(), org=None, args=(),
                    extra_files=[], watch_stdin_resume=False, save_run_record=True)
    defaults.update(kwargs)
    with ctx:
        with pytest.raises(SystemExit) as exc:
            cli_python.run_python_internal(ctx, str(script), '10.0.0.5', **{
                k: defaults.pop(k) for k in ('env', 'passenv', 'kill', 'download', 'allow_overwrite',
                                             'signum', 'timeout', 'detach', 'port', 'org', 'args')},
                **defaults)
    return exc.value.code


def test_download_brings_back_every_output_and_the_record_in_a_run_folder(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0),
                          outputs={'results.csv': b'a,b\n', 'plots/v.png': b'png'})
    assert run(tmp_path, monkeypatch, session, labels={'execution': 'EX-1'}) == 0
    folder = tmp_path / session.run_id
    assert (folder / 'results.csv').read_bytes() == b'a,b\n'
    assert (folder / 'plots' / 'v.png').read_bytes() == b'png'
    saved = folder / f'{session.run_id}{crr.RECORD_SUFFIX}'
    assert json.loads(saved.read_text())['runId'] == session.run_id
    err = capsys.readouterr().err
    assert 'Run record:' in err and 'does not match' not in err

    fields = dict((k, v) for k, v in session.posted if k == crr.CLIENT_FIELD)
    sent = json.loads(fields[crr.CLIENT_FIELD])
    assert sent['labels'] == {'execution': 'EX-1'}
    assert sent['files'][0]['sha256'] == sha(b'print("hello")\n')
    assert ('env', f'LAGER_PROCESS_ID={session.run_id}') in session.posted


def test_a_download_that_differs_from_the_record_is_warned_about(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0), outputs={'results.csv': b'a,b\n'})
    session.served = {}

    def tampered(box, filename):
        return FakeDownload(b'changed')
    session.download_file = tampered
    run(tmp_path, monkeypatch, session)
    assert 'does not match the hash' in capsys.readouterr().err


def test_an_output_name_that_leaves_the_run_folder_is_not_written(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0), outputs={'../../../evil': b'1'})
    run(tmp_path, monkeypatch, session)
    assert session.fetched == []
    assert 'leaves the run folder' in capsys.readouterr().err
    assert not (tmp_path.parent / 'evil').exists()


def test_a_record_run_id_that_is_a_path_does_not_move_the_run_folder(tmp_path, monkeypatch):
    # The runId names the local folder and the saved record, and it comes off
    # the network like the output names do: one that climbs out of the current
    # directory must not decide where files are written.
    work = tmp_path / 'work'
    work.mkdir()

    class PathRunIdSession(FakeSession):
        def get_run_record(self, box, run_id):
            resp = super().get_run_record(box, run_id)
            resp._body = dict(resp._body, runId='../escaped')
            return resp

    session = PathRunIdSession(frames((1, b'hello\n'), exit_code=0))
    assert run(work, monkeypatch, session) == 0
    assert not (tmp_path / 'escaped').exists()
    assert not (tmp_path / f'escaped{crr.RECORD_SUFFIX}').exists()
    saved = work / session.run_id / f'{session.run_id}{crr.RECORD_SUFFIX}'
    assert json.loads(saved.read_text())['runId'] == '../escaped'


class TestRunFolder:
    def test_a_plain_run_id_names_the_folder(self):
        assert crr.run_folder({'runId': 'r1'}, 'client') == 'r1'

    @pytest.mark.parametrize('bad', ['..', '.', '', '../x', 'a/b', '/abs', 'a\\b', None, 7])
    def test_a_run_id_that_is_not_a_plain_name_falls_back_to_the_client_id(self, bad):
        assert crr.run_folder({'runId': bad}, 'client') == 'client'


def test_a_mismatched_log_is_warned_about(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), (1, b'more\n'), exit_code=0))
    run(tmp_path, monkeypatch, session)
    assert 'does not match the log' in capsys.readouterr().err


def test_a_run_that_saves_no_record_writes_no_file(tmp_path, monkeypatch):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0))
    run(tmp_path, monkeypatch, session, download=False, save_run_record=False)
    assert sorted(p.name for p in tmp_path.iterdir()) == ['t.py']


def test_download_help_says_where_the_record_goes():
    # Only --download saves a record on this computer, so its help has to say
    # so: the record comes with the files, and the box keeps one regardless.
    from click.testing import CliRunner
    result = CliRunner().invoke(cli_python.python, ['--help'], terminal_width=200)
    assert result.exit_code == 0
    text = ' '.join(result.output.split())
    assert '--no-run-record' not in text
    assert 'every file it wrote to lager.output_dir()' in text
    assert 'folder in the current directory named after the run' in text
    assert 'Without --download nothing is saved on this computer' in text
    assert 'BOX_PATH' not in text and '--allow-overwrite' not in text
    assert 'most recent 500' in text


def test_a_box_without_records_is_silent(tmp_path, monkeypatch, capsys):
    session = FakeSession(frames((1, b'hello\n'), exit_code=0), record_status=404)
    assert run(tmp_path, monkeypatch, session) == 0
    assert 'Run record' not in capsys.readouterr().err


def test_a_stream_that_ends_without_an_exit_is_not_a_success(tmp_path, monkeypatch):
    """It used to exit 0: nothing after the read loop set a code."""
    session = FakeSession(frames((1, b'hello\n')))
    assert run(tmp_path, monkeypatch, session) != 0


def test_an_unset_passenv_is_a_usage_error_not_a_traceback(tmp_path, monkeypatch):
    monkeypatch.delenv('NOT_SET_ANYWHERE', raising=False)
    monkeypatch.chdir(tmp_path)
    script = tmp_path / 't.py'
    script.write_text('x')
    ctx = click.Context(click.Command('python'), obj=FakeObj(FakeSession(b'')))
    with ctx, pytest.raises(click.UsageError, match='NOT_SET_ANYWHERE'):
        cli_python.run_python_internal(ctx, str(script), '10.0.0.5', [], ['NOT_SET_ANYWHERE'],
                                       False, (), False, 'SIGTERM', 0, False, (), None, ())


# ------------------------------------------------- save_and_check fetch ---

class FinalizingSession:
    """A box that answers 202 a few times, then the final record."""

    def __init__(self, pending, record):
        self.pending = pending
        self.record = record
        self.calls = 0

    def get_run_record(self, box, run_id):
        self.calls += 1
        if self.calls <= self.pending:
            return FakeJSON(202, {'status': 'open', 'runId': run_id})
        return FakeJSON(200, self.record)


def test_the_local_copy_waits_for_a_box_still_finalizing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record = {'runId': 'r1', 'outputs': [], 'log': {'sha256': '0' * 64, 'size': 0}}
    session = FinalizingSession(pending=2, record=record)
    assert crr.fetch(session, 'box', 'r1') == record
    assert session.calls == 3


def test_the_local_copy_gives_up_after_a_minute_and_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    session = FinalizingSession(pending=99, record={})
    assert crr.fetch(session, 'box', 'r1') is None
    assert session.calls == crr.FETCH_ATTEMPTS
    assert 'did not finish the record in time' in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_the_old_download_path_is_a_usage_error_that_says_what_changed(tmp_path, monkeypatch):
    from click.testing import CliRunner
    monkeypatch.chdir(tmp_path)
    (tmp_path / 't.py').write_text('print(1)\n')
    result = CliRunner().invoke(cli_python.python, ['t.py', '--download', '/tmp/lager-output/results.csv'])
    assert result.exit_code == 2
    assert '--download no longer takes a path' in result.output
    assert 'lager.output_dir()' in result.output


class TestLocalPath:
    record = {'runId': 'r1'}

    def test_keeps_the_layout_below_the_run_folder(self):
        assert crr.local_path(self.record, '/tmp/lager-output/runs/r1/plots/v.png') == os.path.join('plots', 'v.png')

    def test_an_old_declared_download_goes_in_by_its_basename(self):
        assert crr.local_path(self.record, '/tmp/lager-output/results.csv') == 'results.csv'

    def test_refuses_to_climb_out(self):
        assert crr.local_path(self.record, '/tmp/lager-output/runs/r1/../../x') is None
        assert crr.local_path(self.record, '/tmp/lager-output/runs/r1/') is None


# ------------------------------------------------- box error responses ---

class FakeErrorResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        if isinstance(self._body, str):
            raise ValueError('not JSON')
        return self._body


class RefusingSession(FakeSession):
    def __init__(self, status, body):
        super().__init__(b'')
        self.response = FakeErrorResponse(status, body)

    def run_python(self, box, files, run_id=None):
        return self.response


def refused(tmp_path, monkeypatch, capsys, status, body):
    with pytest.raises((SystemExit, click.exceptions.Exit)) as exc:
        run(tmp_path, monkeypatch, RefusingSession(status, body))
    code = getattr(exc.value, 'exit_code', None)
    assert (exc.value.code if code is None else code) == 1
    return capsys.readouterr().err


def test_a_503_shows_why_the_box_refused_instead_of_try_again_later(tmp_path, monkeypatch, capsys):
    """A collected-mode box that cannot record a run answers 503 with the
    cause and the fix. The CLI printed "temporarily unavailable, try again
    later" over it, which sent a user chasing an outage that did not exist."""
    reason = ("This box is in collected mode ... [Errno 13] Permission denied: "
              "'/etc/lager/run_records/open'")
    err = refused(tmp_path, monkeypatch, capsys, 503, {'error': reason, 'status': 'error'})
    assert 'HTTP 503' in err
    assert reason in err
    assert 'Try again later' not in err


def test_a_503_without_a_reason_keeps_the_generic_hint(tmp_path, monkeypatch, capsys):
    err = refused(tmp_path, monkeypatch, capsys, 503, '<html>Service Unavailable</html>')
    assert 'Try again later' in err
    assert '<html>' not in err


@pytest.mark.parametrize('status', [401, 403, 404, 500, 502])
def test_every_known_status_shows_the_box_reason(tmp_path, monkeypatch, capsys, status):
    err = refused(tmp_path, monkeypatch, capsys, status, {'error': 'the actual reason'})
    assert f'HTTP {status}' in err
    assert 'the actual reason' in err


def test_an_unknown_status_still_shows_a_body_that_is_not_json(tmp_path, monkeypatch, capsys):
    err = refused(tmp_path, monkeypatch, capsys, 418, 'no coffee here')
    assert 'HTTP 418' in err
    assert 'no coffee here' in err
