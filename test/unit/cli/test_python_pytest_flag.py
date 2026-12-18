# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""`lager python --pytest` on the client (cli/commands/development/python.py).

What the client must get right: it sends ``runner=pytest``, it uploads a
single test file under its own name and names it to pytest, it passes the
per-test timeout and the user's own pytest arguments through, and it refuses
to send a test suite to a box that would execute it as a script instead.
"""

from __future__ import annotations

import io
import os
import signal
import sys
import zipfile
from unittest import mock

import click
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, '..', '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import cli.commands.development.python  # noqa: E402,F401
cli_python = sys.modules['cli.commands.development.python']


@pytest.fixture(autouse=True)
def _restore_dispositions():
    saved = {sig: signal.getsignal(sig) for sig in cli_python._STOP_SIGNALS}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


class FakeStream:
    status_code = 200
    headers = {'Lager-Output-Version': '1'}

    def iter_content(self, chunk_size=1):
        body = b'- 1 0'  # an exit frame: code 0
        for i in range(0, len(body), chunk_size):
            yield body[i:i + chunk_size]


class FakeSession:
    def __init__(self):
        self.posted = None

    def run_python(self, box, files, run_id=None):
        self.posted = files
        return FakeStream()

    def kill_python(self, *a, **k):
        return mock.Mock(status_code=200)


class FakeObj:
    debug = False

    def __init__(self, session):
        self.session = session

    def get_session_for_box(self, box, box_name=None):
        return self.session


def run(tmp_path, monkeypatch, runnable, **kwargs):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('LAGER_CONFIG_FILE_DIR', str(tmp_path))
    session = FakeSession()
    ctx = click.Context(click.Command('python'), obj=FakeObj(session))
    with ctx:
        with pytest.raises(SystemExit) as exc:
            cli_python.run_python_internal(
                ctx, str(runnable), '10.0.0.5', [], [], False, False, False, 'SIGTERM', 0,
                False, (), None, kwargs.pop('args', ()), extra_files=[],
                watch_stdin_resume=False, **kwargs)
    assert exc.value.code == 0
    return session.posted


def fields(posted, name):
    return [v for k, v in posted if k == name]


def zip_names(posted):
    data = fields(posted, 'module')[0]
    return zipfile.ZipFile(io.BytesIO(bytes(data))).namelist()


def test_a_test_file_is_sent_under_its_own_name_and_named_to_pytest(tmp_path, monkeypatch):
    test_file = tmp_path / 'test_power.py'
    test_file.write_text('def test_x(): pass\n')
    posted = run(tmp_path, monkeypatch, test_file, runner='pytest', test_timeout=30.0,
                 args=('-k', 'rail'))
    assert fields(posted, 'runner') == ['pytest']
    assert fields(posted, 'args') == ['test_power.py', '--lager-test-timeout=30', '-k', 'rail']
    assert zip_names(posted) == ['test_power.py']


def test_a_test_folder_is_sent_as_is(tmp_path, monkeypatch):
    suite = tmp_path / 'tests'
    suite.mkdir()
    (suite / 'test_a.py').write_text('def test_x(): pass\n')
    posted = run(tmp_path, monkeypatch, suite, runner='pytest')
    assert fields(posted, 'runner') == ['pytest']
    assert fields(posted, 'args') == []
    assert zip_names(posted) == ['test_a.py']


def test_a_plain_run_sends_no_runner(tmp_path, monkeypatch):
    script = tmp_path / 't.py'
    script.write_text('print(1)\n')
    posted = run(tmp_path, monkeypatch, script)
    assert fields(posted, 'runner') == []
    assert fields(posted, 'module') == [] and len(fields(posted, 'script')) == 1


def test_pytest_args_helper():
    assert cli_python.pytest_args('/nonexistent-dir', None, ('-x',)) == ('-x',)
    assert cli_python.pytest_args(__file__, 2.5, ()) == (os.path.basename(__file__),
                                                         '--lager-test-timeout=2.5')


class TestCapability:
    @staticmethod
    def _status(caps):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'capabilities': caps}
        return resp

    def test_supported(self):
        with mock.patch('requests.get', return_value=self._status({'pythonPytest': True})):
            assert cli_python.box_supports_pytest('10.0.0.5') is True

    @pytest.mark.parametrize('caps', [{}, {'pythonPytest': False}, None])
    def test_an_older_box_is_not(self, caps):
        with mock.patch('requests.get', return_value=self._status(caps)):
            assert cli_python.box_supports_pytest('10.0.0.5') is False

    def test_an_unreachable_box_is_not(self):
        with mock.patch('requests.get', side_effect=OSError('down')):
            assert cli_python.box_supports_pytest('10.0.0.5') is False


def _invoke(tmp_path, monkeypatch, argv, supported):
    from click.testing import CliRunner
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'test_a.py').write_text('def test_x(): pass\n')
    with mock.patch('cli.box_storage.resolve_and_validate_box', return_value='10.0.0.5'), \
            mock.patch.object(cli_python, 'box_supports_pytest', return_value=supported), \
            mock.patch.object(cli_python, 'run_python_internal') as internal:
        result = CliRunner().invoke(cli_python.python, argv, obj=mock.Mock(),
                                    env={'LAGER_AUTO_LOCK_DISABLE': '1'})
    return result, internal


def test_an_older_box_is_refused_before_anything_is_sent(tmp_path, monkeypatch):
    result, internal = _invoke(tmp_path, monkeypatch, ['test_a.py', '--pytest'], supported=False)
    assert result.exit_code == 1
    assert 'does not support --pytest' in result.output
    internal.assert_not_called()


def test_the_flags_reach_the_run(tmp_path, monkeypatch):
    result, internal = _invoke(tmp_path, monkeypatch,
                               ['test_a.py', '--pytest', '--test-timeout', '5', '--', '-x'],
                               supported=True)
    assert result.exit_code == 0, result.output
    kwargs = internal.call_args.kwargs
    assert kwargs['runner'] == 'pytest' and kwargs['test_timeout'] == 5.0
    # positional: ..., org, args, add_file
    assert internal.call_args.args[-2] == ('-x',)


def test_test_timeout_without_pytest_is_a_usage_error(tmp_path, monkeypatch):
    result, internal = _invoke(tmp_path, monkeypatch, ['test_a.py', '--test-timeout', '5'],
                               supported=True)
    assert result.exit_code == 2 and '--test-timeout needs --pytest' in result.output
    internal.assert_not_called()
