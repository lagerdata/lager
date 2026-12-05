# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The shared pieces that keep every command in the JSON output contract.

* ``json_stderr_backstop``: in JSON mode, a plain-text stderr line becomes an
  error envelope (when the command fails without one) or a JSON warning.
* ``run_script_json``: ``run_backend`` in JSON mode, for the commands that run
  a box script (logic, the scope cursors and bus triggers): one object.
* A plain ``click.Abort`` is the envelope in JSON mode, not "Aborted!".
* A group run without a subcommand lists its subcommands as JSON.

test_json_sweep.py checks every command against the contract; these pin the
mechanisms themselves.
"""

import json

import click
import pytest
from click.testing import CliRunner

from cli import exit_codes, output


@pytest.fixture
def command():
    """Register a throwaway command on the root group for one test."""
    from cli.main import cli
    added = []

    def register(fn):
        cmd = click.command(name=f'json-tail-{len(added)}', hidden=True)(fn)
        cli.add_command(cmd)
        added.append(cmd.name)
        return cmd.name

    yield register
    for name in added:
        cli.commands.pop(name, None)


def _run(*argv, env=None):
    from cli.main import cli
    output.reset_mode()
    return CliRunner().invoke(cli, list(argv), env=env or {})


def _lines(text):
    return [json.loads(line) for line in text.strip().splitlines() if line.strip()]


JSON = {'LAGER_OUTPUT': 'json'}


class TestBackstop:
    def test_a_plain_error_and_a_failing_exit_become_one_envelope(self, command):
        def fn():
            click.secho('Detail about the box.', err=True)
            click.secho('Error: the thing failed', fg='red', err=True)
            raise SystemExit(4)
        name = command(fn)
        result = _run(name, env=JSON)
        assert result.exit_code == 4
        assert result.stdout == ''
        (line,) = _lines(result.stderr)
        assert line['error']['problem'] == 'the thing failed'
        assert line['error']['cause'] == 'Detail about the box.'
        assert line['error']['code'] == 'unreachable'
        assert output.backstop_lines == ['Detail about the box.', 'Error: the thing failed']

    def test_an_exit_code_lager_does_not_name_is_a_failure(self, command):
        def fn():
            click.echo('oops', err=True)
            raise SystemExit(42)
        result = _run(command(fn), env=JSON)
        assert result.exit_code == 42
        assert _lines(result.stderr)[0]['error']['code'] == 'failure'

    def test_plain_lines_of_a_command_that_succeeds_are_warnings(self, command):
        def fn():
            click.echo('Note: something to know', err=True)
            click.echo('{"ok": true}')
        result = _run(command(fn), env=JSON)
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {'ok': True}
        assert _lines(result.stderr) == [
            {'warning': {'message': 'Note: something to know', 'fixes': []}}]

    def test_json_lines_pass_through_and_no_second_envelope(self, command):
        def fn():
            click.echo('a plain line first', err=True)
            from cli.errors import die
            die('the real error', exit_code=exit_codes.NOT_FOUND)
        result = _run(command(fn), env=JSON)
        assert result.exit_code == exit_codes.NOT_FOUND
        lines = _lines(result.stderr)
        errors = [line for line in lines if 'error' in line]
        assert [e['error']['problem'] for e in errors] == ['the real error']
        assert {'warning': {'message': 'a plain line first', 'fixes': []}} in lines

    def test_bytes_written_to_the_buffer_are_held_too(self, command):
        def fn():
            import sys
            sys.stderr.buffer.write(b'\x1b[32mConnected\x1b[0m\r\n')
            raise SystemExit(1)
        result = _run(command(fn), env=JSON)
        assert _lines(result.stderr)[0]['error']['problem'] == 'Connected'

    def test_text_mode_is_untouched(self, command):
        def fn():
            click.secho('Error: the thing failed', err=True)
            raise SystemExit(1)
        result = _run(command(fn))
        assert result.stderr == 'Error: the thing failed\n'


class TestAbort:
    def test_a_plain_abort_is_an_envelope_in_json_mode(self, command):
        def fn():
            raise click.Abort()
        name = command(fn)
        result = _run(name, env=JSON)
        assert result.exit_code == 1
        assert _lines(result.stderr)[0]['error']['problem'] == 'Aborted.'
        assert 'Aborted!' in _run(name).stderr


class TestGroupHelp:
    def test_a_group_without_a_subcommand_lists_them_as_json(self):
        result = _run('binaries', env=JSON)
        assert result.exit_code == 0, result.output
        body = json.loads(result.stdout)
        assert body['command'] == 'binaries'
        assert {'add', 'list', 'remove'} <= set(body['subcommands'])

    def test_text_mode_prints_the_help(self):
        assert 'Usage:' in _run('binaries').stdout


class TestRunScriptJson:
    """``run_script_json``: the box script's output as one object, or die."""

    def _run(self, monkeypatch, stdout=b'', stderr=b'', code=0):
        from cli.core import net_helpers
        from cli.core.utils import StreamDatatypes

        def fake(ctx, path, box, *a, callback=None, **k):
            state = None
            for item in ((StreamDatatypes.STDOUT, stdout), (StreamDatatypes.STDERR, stderr),
                         (StreamDatatypes.EXIT, code)):
                done, state = callback(*item, state)
                if done:
                    return state
        import importlib
        # The module, not the `python` command the package also exports.
        python_mod = importlib.import_module('cli.commands.development.python')
        monkeypatch.setattr(python_mod, 'run_python_internal', fake)

        @click.command()
        @click.pass_context
        def cmd(ctx):
            output.set_mode('json')
            net_helpers.run_backend(ctx, '192.0.2.10', 'scope.py', 'measure_freq',
                                    netname='scope1', mcu=None)
        return CliRunner().invoke(cmd, [])

    def test_a_number_is_the_value(self, monkeypatch):
        result = self._run(monkeypatch, stdout=b'\x1b[32m1000.5\x1b[0m\n')
        assert json.loads(result.stdout) == {
            'netname': 'scope1', 'action': 'measure_freq', 'output': '1000.5', 'value': 1000.5}

    def test_text_is_the_output(self, monkeypatch):
        result = self._run(monkeypatch, stdout=b'Cursor A set\n')
        assert json.loads(result.stdout)['output'] == 'Cursor A set'

    def test_a_json_line_from_the_script_is_the_result(self, monkeypatch):
        result = self._run(monkeypatch, stdout=b'working\n{"status": "ok", "n": 2}\n')
        assert json.loads(result.stdout) == {
            'netname': 'scope1', 'action': 'measure_freq', 'status': 'ok', 'n': 2}

    def test_a_failure_is_the_envelope(self, monkeypatch):
        result = self._run(monkeypatch, stderr=b'\x1b[31mError: no frequency\x1b[0m\n', code=1)
        assert result.exit_code == exit_codes.FAILURE
        assert result.stdout == ''
        assert _lines(result.stderr)[0]['error']['problem'] == 'no frequency'

    def test_exit_2_stays_a_usage_error(self, monkeypatch):
        result = self._run(monkeypatch, stdout=b'Only edge trigger is supported\n', code=2)
        assert result.exit_code == exit_codes.USAGE
        assert _lines(result.stderr)[0]['error']['problem'] == 'Only edge trigger is supported'


def test_logs_size_names_an_unknown_box(lager, fake_box):
    """`logs size --box NAME` for a box that is not saved: exit 3, the envelope."""
    result = lager('--output', 'json', 'logs', 'size', '--box', 'no-such-box')
    assert result.exit_code == exit_codes.NOT_FOUND
    assert result.stdout == ''
    assert "No box named 'no-such-box'" in _lines(result.stderr)[0]['error']['problem']


def test_a_local_json_flag_does_not_leave_the_process_in_json_mode(lager, fake_box):
    """`--json` on one command must not make the next command print JSON.

    The commands that print one object with ``echo_json`` leave the mode
    alone, so a second command in the same process (the `lager terminal`
    REPL) still prints text.
    """
    fake_box.net('usb1', 'usb', instrument='acroname')
    fake_box.answer = lambda url, body: {'success': True, 'message': 'enabled', 'enabled': True}
    first = lager('usb', 'usb1', 'state', '--json', '--box', 'bench-a')
    assert json.loads(first.stdout)['enabled'] is True
    output._json_flag_given = False  # the next process would start clean too
    second = lager('usb', 'usb1', 'state', '--box', 'bench-a')
    assert second.stdout == '[OK] enabled\n'
    assert output.resolve_mode() == 'text'


class TestAgentGuide:
    """The guide is a document: text in JSON mode too, so an agent can grep it.
    The list of topics is data, and is JSON."""

    def test_a_topic_is_text_in_json_mode(self):
        result = _run('agent', 'guide', '--topic', 'commands', env=JSON)
        assert result.exit_code == 0
        assert result.stdout.startswith('<!-- Generated by tools/gen_agent_commands.py')
        assert '**read**' in result.stdout
        assert result.stderr == ''

    def test_the_topic_list_is_json(self):
        result = _run('agent', 'guide', '--list', env=JSON)
        assert 'commands' in json.loads(result.stdout)['topics']


class TestConfirmUnderALocalJsonFlag:
    """A command's own --json with stdin piped: the question is a JSON warning,
    the answer comes from stdin, and stdout holds only the JSON result."""

    def _cmd(self, command):
        def fn(as_json):
            output.confirm('Drive the pins?', declined_message='Aborted.')
            output.echo_json({'done': True})
        return command(click.option('--json', 'as_json', is_flag=True)(fn))

    def test_yes_on_stdin_proceeds(self, command):
        from cli.main import cli
        name = self._cmd(command)
        output.reset_mode()
        result = CliRunner().invoke(cli, [name, '--json'], input='y\n')
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {'done': True}
        assert _lines(result.stderr) == [
            {'warning': {'message': 'Drive the pins? [y/N]', 'fixes': []}}]

    def test_no_on_stdin_is_declined(self, command):
        from cli.main import cli
        name = self._cmd(command)
        output.reset_mode()
        result = CliRunner().invoke(cli, [name, '--json'], input='n\n')
        assert result.exit_code == exit_codes.DECLINED
        assert result.stdout == ''

    def test_no_answer_needs_approval(self, command):
        from cli.main import cli
        name = self._cmd(command)
        output.reset_mode()
        result = CliRunner().invoke(cli, [name, '--json'], input='')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert result.stdout == ''
        assert 'error' in _lines(result.stderr)[-1]
