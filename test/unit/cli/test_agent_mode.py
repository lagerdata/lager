# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Agent mode: what a script or AI agent driving `lager` can rely on.

* `--output json` / `LAGER_OUTPUT=json` select JSON output, and a failure in
  that mode is one JSON envelope on stderr.
* Exit codes name the failure (cli.exit_codes), so a caller can tell an
  unreachable box from a missing net from a refused lock.
* A confirmation nobody can answer fails fast with exit 8 instead of hanging
  or reading as success, and a "no" exits 7 instead of 0.
* Bare `lager` with no terminal prints help instead of opening the REPL.
"""

import json

import click
import pytest
from click.testing import CliRunner

from cli import exit_codes, output
from cli.errors import LagerError, connection_error, die


def _envelope(text):
    """The one JSON error line in ``text`` (stderr)."""
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, text
    body = json.loads(lines[0])
    assert set(body) == {'error'}
    return body['error']


# ---------------------------------------------------------------------------
# Output mode
# ---------------------------------------------------------------------------

class TestResolveMode:
    def test_default_is_text(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', 'hello'])
        assert output.resolve_mode() == 'text'

    def test_env_selects_json(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', 'hello'])
        monkeypatch.setenv('LAGER_OUTPUT', 'JSON')
        assert output.resolve_mode() == 'json'

    def test_unknown_env_value_is_ignored(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', 'hello'])
        monkeypatch.setenv('LAGER_OUTPUT', 'yaml')
        assert output.resolve_mode() == 'text'

    @pytest.mark.parametrize('argv', [
        ['lager', '--output', 'json', 'hello'],
        ['lager', '--output=json', 'hello'],
        ['lager', '--debug', '--output', 'json', 'hello'],
    ])
    def test_root_option_in_argv_selects_json_before_parsing(self, monkeypatch, argv):
        monkeypatch.setattr('sys.argv', argv)
        assert output.resolve_mode() == 'json'

    def test_output_after_the_command_name_is_not_the_root_option(self, monkeypatch):
        # `lager python t.py --output json` passes --output to the script.
        monkeypatch.setattr('sys.argv', ['lager', 'python', 't.py', '--output', 'json'])
        assert output.resolve_mode() == 'text'

    def test_flag_beats_env(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', '--output', 'text', 'hello'])
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        assert output.resolve_mode() == 'text'

    def test_trailing_output_with_no_value_falls_back_to_env(self, monkeypatch):
        # `lager --output` with nothing after it: no crash, and the env var
        # still decides.
        monkeypatch.setattr('sys.argv', ['lager', '--output'])
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        assert output.resolve_mode() == 'json'

    def test_unknown_flag_value_falls_back_to_env(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', '--output=yaml', 'hello'])
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        assert output.resolve_mode() == 'json'

    def test_a_commands_json_flag_switches_the_process(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', 'nets', 'show', '--json'])
        assert output.wants_json(local=False) is False
        assert output.wants_json(local=True) is True
        assert output.resolve_mode() == 'json'


class TestPromptsAllowed:
    @pytest.mark.parametrize('value', ['', '0', 'false', 'No', ' off '])
    def test_false_values_of_noninteractive_still_allow_prompts(self, monkeypatch, value):
        monkeypatch.setattr('sys.argv', ['lager', 'hello'])
        monkeypatch.setenv('LAGER_NONINTERACTIVE', value)
        assert output.prompts_allowed() is True

    @pytest.mark.parametrize('value', ['1', 'true', 'YES', 'on'])
    def test_true_values_of_noninteractive_stop_prompts(self, monkeypatch, value):
        monkeypatch.setattr('sys.argv', ['lager', 'hello'])
        monkeypatch.setenv('LAGER_NONINTERACTIVE', value)
        assert output.prompts_allowed() is False

    def test_unset_noninteractive_allows_prompts(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', 'hello'])
        monkeypatch.delenv('LAGER_NONINTERACTIVE', raising=False)
        assert output.prompts_allowed() is True

    def test_json_mode_stops_prompts(self, monkeypatch):
        monkeypatch.setattr('sys.argv', ['lager', '--output', 'json', 'hello'])
        monkeypatch.delenv('LAGER_NONINTERACTIVE', raising=False)
        assert output.prompts_allowed() is False


class TestEmit:
    def test_json_is_one_compact_object_on_stdout(self, capsys):
        output.set_mode('json')
        output.emit({'a': 1}, lambda d: click.echo('human'))
        out = capsys.readouterr().out
        assert json.loads(out) == {'a': 1}
        assert out.count('\n') == 1

    def test_text_calls_the_human_renderer(self, capsys):
        output.emit({'a': 1}, lambda d: click.echo(f"a is {d['a']}"))
        assert capsys.readouterr().out == 'a is 1\n'

    def test_json_must_be_an_object(self):
        output.set_mode('json')
        with pytest.raises(TypeError):
            output.emit([1, 2])


class TestRootOption:
    def test_version_as_json(self, lager):
        result = lager('--output', 'json', '--version')
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {'version': __import__('cli').__version__}

    def test_mode_does_not_leak_into_the_next_invocation(self, lager):
        lager('--output', 'json', '--version')
        result = lager('--version')
        assert not result.stdout.startswith('{')


# ---------------------------------------------------------------------------
# Error envelope
# ---------------------------------------------------------------------------

class TestErrorEnvelope:
    def test_lager_error_in_json_mode(self, capsys):
        output.set_mode('json')
        LagerError('Boom.', cause='Because.', fixes=['Do X'],
                   exit_code=exit_codes.UNREACHABLE).show()
        err = _envelope(capsys.readouterr().err)
        assert err['code'] == 'unreachable'
        assert err['exit_code'] == 4
        assert err['problem'] == 'Boom.'
        assert err['cause'] == 'Because.'
        assert err['fixes'] == ['Do X']
        assert err['lager_version']

    def test_text_mode_is_unchanged(self, capsys):
        LagerError('Boom.', fixes=['Do X']).show()
        err = capsys.readouterr().err
        assert 'Error: Boom.' in err
        assert '{' not in err

    def test_explicit_code_overrides_the_derived_one(self, capsys):
        output.set_mode('json')
        LagerError('x', code='custom_thing').show()
        assert _envelope(capsys.readouterr().err)['code'] == 'custom_thing'

    def test_die_uses_the_envelope(self, capsys):
        output.set_mode('json')
        with pytest.raises(SystemExit) as exc:
            die('Gone.', exit_code=exit_codes.NOT_FOUND)
        assert exc.value.code == 3
        assert _envelope(capsys.readouterr().err)['code'] == 'not_found'

    def test_usage_error_in_json_mode(self, lager):
        result = lager('--output', 'json', 'nets', '--no-such-option')
        assert result.exit_code == 2
        err = _envelope(result.stderr)
        assert err['code'] == 'usage'
        assert 'no-such-option' in err['problem']
        assert any('--help' in fix for fix in err['fixes'])
        assert result.stdout == ''

    def test_usage_error_in_text_mode_keeps_clicks_message(self, lager):
        result = lager('nets', '--no-such-option')
        assert result.exit_code == 2
        assert 'Usage:' in result.stderr
        assert '{' not in result.stderr

    def test_root_usage_error_in_json_mode(self, lager, monkeypatch):
        # Root options fail to parse before any callback runs, so only the
        # argv sniff can see --output; CliRunner does not set sys.argv.
        argv = ['--output', 'json', '--no-such-root-option']
        monkeypatch.setattr('sys.argv', ['lager', *argv])
        result = lager(*argv)
        assert result.exit_code == 2
        assert _envelope(result.stderr)['code'] == 'usage'


# ---------------------------------------------------------------------------
# Exit codes
# ---------------------------------------------------------------------------

class TestExitCodeTable:
    def test_codes_do_not_collide_with_pass_through_codes(self):
        ours = set(exit_codes.NAMES)
        assert not ours & {75, 124, 127, 130, 137, 255}
        assert all(code < 64 for code in ours)

    @pytest.mark.parametrize('message, code', [
        ('Read timed out.', exit_codes.TIMEOUT),
        ('[Errno 61] Connection refused', exit_codes.UNREACHABLE),
        ('Failed to resolve host', exit_codes.UNREACHABLE),
        ('No route to host', exit_codes.UNREACHABLE),
        ('something else entirely', exit_codes.UNREACHABLE),
    ])
    def test_connection_failures(self, message, code):
        assert connection_error(OSError(message), host='10.0.0.1').exit_code == code

    def test_unknown_box_is_not_found(self, monkeypatch):
        import cli.box_storage as bs
        monkeypatch.setattr(bs, 'list_boxes', lambda: {})
        assert bs.box_not_found_error('nope').exit_code == exit_codes.NOT_FOUND

    def test_no_box_selected_is_usage(self, monkeypatch):
        import cli.box_storage as bs
        from cli.context.core import get_default_box
        monkeypatch.delenv('LAGER_BOX', raising=False)
        monkeypatch.setattr(bs, 'list_boxes', lambda: {})

        class _Obj:
            default_box = None

        class _Ctx:
            obj = _Obj()

        with pytest.raises(LagerError) as exc:
            get_default_box(_Ctx())
        assert exc.value.exit_code == exit_codes.USAGE

    @pytest.mark.parametrize('mode', ['text', 'json'])
    def test_foreign_lock_exits_locked(self, capsys, mode):
        from cli.box_storage import _exit_locked
        output.set_mode(mode)
        with pytest.raises(SystemExit) as exc:
            _exit_locked('bench-a', 'someone@host', waited=30)
        assert exc.value.code == exit_codes.LOCKED
        err = capsys.readouterr().err
        if mode == 'json':
            env = _envelope(err)
            assert env['code'] == 'locked'
            assert 'someone@host' in env['problem']
        else:
            assert "Error: Box 'bench-a' is locked by someone@host" in err
            assert 'Gave up after waiting 30s.' in err

    def test_quiet_lock_refusal_prints_nothing(self, capsys):
        from cli.box_storage import _exit_locked
        with pytest.raises(SystemExit):
            _exit_locked('bench-a', 'someone', quiet=True)
        assert capsys.readouterr().err == ''


class TestValidateNetExists:
    def _run(self, monkeypatch, records, reachable):
        import cli.core.net_helpers as nh
        monkeypatch.setattr(nh, 'fetch_nets_checked', lambda box: (records, reachable))

        @click.command()
        @click.pass_context
        def cmd(ctx):
            nh.validate_net_exists(ctx, '10.0.0.1', 'psu9', 'power-supply')

        return CliRunner().invoke(cmd, [])

    def test_missing_net_is_not_found(self, monkeypatch):
        result = self._run(monkeypatch, [{'name': 'psu1', 'role': 'power-supply'}], True)
        assert result.exit_code == exit_codes.NOT_FOUND
        assert "Net 'psu9' with role 'power-supply' not found" in result.stderr
        assert 'Available power-supply nets: psu1' in result.stderr

    def test_unreachable_box_is_unreachable(self, monkeypatch):
        result = self._run(monkeypatch, [], False)
        assert result.exit_code == exit_codes.UNREACHABLE
        assert 'cannot reach box' in result.stderr

    def test_missing_net_as_json(self, monkeypatch):
        output.set_mode('json')
        result = self._run(monkeypatch, [], True)
        assert result.exit_code == exit_codes.NOT_FOUND
        env = _envelope(result.stderr)
        assert env['code'] == 'not_found'
        assert any('lager nets add' in fix for fix in env['fixes'])


class TestNetCommandHardwareFailure:
    """A net command whose instrument fails on the box (the box answers 502)
    is still a JSON envelope, not a bare "Error:" line, in JSON mode."""

    @pytest.fixture
    def broken_adc(self, fake_box):
        fake_box.net('adc1', 'adc')
        fake_box.status = 502
        fake_box.answer = lambda url, body: {
            'success': False,
            'error': 'Hardware error: stream read CRC mismatch',
        }
        return fake_box

    @pytest.mark.parametrize('argv', [
        ('--output', 'json', 'adc', 'adc1', '--box', 'bench-a'),
        ('adc', 'adc1', '--box', 'bench-a', '--json'),
    ])
    def test_json_mode_gets_the_envelope(self, lager, broken_adc, argv):
        result = lager(*argv)
        assert result.exit_code == exit_codes.FAILURE
        assert result.stdout == ''
        env = _envelope(result.stderr)
        assert env['code'] == 'failure'
        assert 'stream read CRC mismatch' in env['problem']

    def test_text_mode_keeps_the_error_line(self, lager, broken_adc):
        result = lager('adc', 'adc1', '--box', 'bench-a')
        assert result.exit_code == exit_codes.FAILURE
        assert 'Error: Hardware error: stream read CRC mismatch' in result.stderr


class TestLocalJsonFlagErrors:
    """A command's own `--json` makes its errors envelopes too, without
    turning prompts off the way JSON output mode does."""

    def test_errors_as_json_follows_the_mode(self):
        assert not output.errors_as_json()
        output.set_mode('json')
        assert output.errors_as_json()

    def test_a_set_json_flag_is_noted_and_prompts_stay_on(self):
        @click.command()
        @click.option('--json', 'as_json', is_flag=True)
        def cmd(as_json):
            click.echo(f'{output.errors_as_json()} {output.prompts_allowed()}')

        with output.note_json_flag():
            assert CliRunner().invoke(cmd, ['--json']).output.strip() == 'True True'

    def test_an_unset_json_flag_is_not_noted(self):
        @click.command()
        @click.option('--json', 'as_json', is_flag=True)
        def cmd(as_json):
            click.echo(str(output.errors_as_json()))

        with output.note_json_flag():
            assert CliRunner().invoke(cmd, []).output.strip() == 'False'

    def test_the_hook_is_removed_afterwards(self):
        before = click.Command.invoke
        with output.note_json_flag():
            assert click.Command.invoke is not before
        assert click.Command.invoke is before

    def test_a_lager_error_after_a_local_json_flag_is_an_envelope(self, lager, fake_box):
        # validate_net_exists runs before the command's own JSON branch.
        result = lager('adc', 'nosuch', '--box', 'bench-a', '--json')
        assert result.exit_code == exit_codes.NOT_FOUND
        assert result.stdout == ''
        assert _envelope(result.stderr)['code'] == 'not_found'


# ---------------------------------------------------------------------------
# Confirmations
# ---------------------------------------------------------------------------

class TestConfirmHelper:
    def _run(self, *, yes=False, input=None):
        @click.command()
        def cmd():
            output.confirm('Do it?', yes=yes)
            click.echo('DONE')
        return CliRunner().invoke(cmd, [], input=input)

    def test_yes_skips_the_prompt(self):
        result = self._run(yes=True)
        assert result.exit_code == 0
        assert 'Do it?' not in result.output
        assert 'DONE' in result.output

    def test_approved(self):
        result = self._run(input='y\n')
        assert result.exit_code == 0
        assert 'DONE' in result.output

    def test_declined_exits_declined(self):
        result = self._run(input='n\n')
        assert result.exit_code == exit_codes.DECLINED
        assert 'Aborting' in result.output
        assert 'DONE' not in result.output

    def test_no_answer_on_stdin_is_confirmation_required(self):
        result = self._run(input='')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert 'DONE' not in result.output

    def test_noninteractive_never_prompts(self, monkeypatch):
        monkeypatch.setenv('LAGER_NONINTERACTIVE', '1')
        result = self._run(input='y\n')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert 'Do it?' not in result.stdout
        assert '--yes' in result.stderr

    def test_json_mode_never_prompts(self):
        output.set_mode('json')
        result = self._run(input='y\n')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert result.stdout == ''
        assert _envelope(result.stderr)['code'] == 'confirmation_required'


@pytest.fixture
def power(fake_box):
    fake_box.net('supply1', 'power-supply', instrument='rigol_dp800')
    return fake_box


class TestActuationCommands:
    def test_supply_enable_without_a_human_sends_nothing(self, lager, power, monkeypatch):
        monkeypatch.setenv('LAGER_NONINTERACTIVE', '1')
        result = lager('supply', 'supply1', 'enable')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert power.posts == []

    def test_supply_voltage_with_yes_is_sent(self, lager, power, monkeypatch):
        monkeypatch.setenv('LAGER_NONINTERACTIVE', '1')
        result = lager('supply', 'supply1', 'voltage', '3.3', '--yes')
        assert result.exit_code == 0, result.output
        assert power.posts

    def test_unmigrated_prompt_at_end_of_input_is_confirmation_required(self, lager, fake_box):
        # `defaults delete-all` still calls click.confirm itself; the root
        # group turns its end-of-input Abort into exit 8.
        lager('defaults', 'add', '--supply-net', 'supply1')
        result = lager('defaults', 'delete-all', input='')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert '--yes' in result.stderr


    def test_a_commands_own_abort_is_not_a_confirmation(self, lager, fake_box):
        # `boxes add` raises click.Abort after a validation message; that is
        # not a prompt nobody answered, so it keeps exit 1.
        result = lager('boxes', 'add', '--name', ' ', '--ip', '10.0.0.1',
                        '--user', 'benchuser', input='')
        assert result.exit_code == exit_codes.FAILURE
        assert 'cannot be empty' in result.output


class TestDirectClickPrompts:
    """Commands that call click.confirm / click.prompt themselves.

    In JSON mode or with LAGER_NONINTERACTIVE the root group stops those
    prompts before they print, so stdout keeps only the command's output.
    """

    def test_confirm_in_json_mode_exits_8_and_prints_no_question(self, lager, fake_box):
        lager('defaults', 'add', '--supply-net', 'supply1')
        result = lager('--output', 'json', 'defaults', 'delete-all')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
        assert '?' not in result.stdout
        assert _envelope(result.stderr)['code'] == 'confirmation_required'

    def test_confirm_with_noninteractive_exits_8(self, lager, fake_box, monkeypatch):
        monkeypatch.setenv('LAGER_NONINTERACTIVE', '1')
        lager('defaults', 'add', '--supply-net', 'supply1')
        result = lager('defaults', 'delete-all', input='y\n')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED

    def test_prompts_still_work_for_a_human(self, lager, fake_box):
        lager('defaults', 'add', '--supply-net', 'supply1')
        result = lager('defaults', 'delete-all', input='y\n')
        assert result.exit_code == 0

    def test_a_value_prompt_is_a_usage_error(self, monkeypatch):
        monkeypatch.setenv('LAGER_NONINTERACTIVE', '1')
        with output.guard_prompts():
            with pytest.raises(LagerError) as exc:
                click.prompt('Port')
        assert exc.value.exit_code == exit_codes.USAGE
        assert exc.value.problem == 'Input required: Port'

    def test_the_guard_restores_click(self):
        before = (click.confirm, click.prompt)
        with output.guard_prompts():
            assert click.confirm is not before[0]
        assert (click.confirm, click.prompt) == before


class TestMissingNetBeforeTheQuestion:
    """A missing net exits 3 before lager asks about it."""

    @pytest.mark.parametrize('group,action', [
        ('supply', 'enable'), ('supply', 'disable'),
        ('battery', 'enable'), ('battery', 'disable'),
    ])
    def test_missing_net_is_not_found_not_a_confirmation(self, lager, fake_box, group, action):
        result = lager('--output', 'json', group, 'nosuch', action, '--box', 'bench-a')
        assert result.exit_code == exit_codes.NOT_FOUND
        assert _envelope(result.stderr)['code'] == 'not_found'
        assert fake_box.posts == []


# ---------------------------------------------------------------------------
# Bare `lager`
# ---------------------------------------------------------------------------

def test_bare_lager_without_a_terminal_prints_help_not_the_repl(lager, monkeypatch):
    import cli.main as m

    def _no_repl():
        raise AssertionError('the REPL must not start without a terminal')
    monkeypatch.setattr(m, '_launch_terminal', _no_repl)
    result = lager()
    assert result.exit_code == 0
    assert 'Usage:' in result.output


# ---------------------------------------------------------------------------
# Found on a real bench box: JSON on every line, usage exits, fast failure
# ---------------------------------------------------------------------------

def _json_lines(text):
    """Every non-blank line of ``text``, each parsed as JSON."""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestWarn:
    def test_text_mode_is_a_yellow_line(self):
        @click.command()
        def cmd():
            output.warn('Warning: slow box', fixes=['lager hello --box b'])

        result = CliRunner().invoke(cmd, [])
        assert 'Warning: slow box' in result.stderr
        assert 'lager hello --box b' in result.stderr

    def test_json_mode_is_one_json_line(self):
        output.set_mode('json')

        @click.command()
        def cmd():
            output.warn('Warning: slow box', fixes=['lager hello --box b'])

        result = CliRunner().invoke(cmd, [])
        assert _json_lines(result.stderr) == [
            {'warning': {'message': 'Warning: slow box',
                         'fixes': ['lager hello --box b']}}]


class TestNetCommandResultInJsonMode:
    """A command that leaves its output to post_net_command (`scope NET
    acquire`, scope settings, i2c/spi config) prints the box's result as one
    JSON object in JSON mode, not "[OK] <message>"."""

    @pytest.fixture
    def scope_box(self, fake_box):
        fake_box.net('scope1', 'scope', instrument='picoscope')
        fake_box.answer = lambda url, body: {
            'success': True, 'message': 'Acquisition normal', 'value': 'normal',
            'warnings': ['count ignored in normal mode'],
        }
        return fake_box

    @pytest.mark.parametrize('prefix', [('--output', 'json'), ()])
    def test_json_mode_prints_the_result(self, lager, scope_box, monkeypatch, prefix):
        if not prefix:
            monkeypatch.setenv('LAGER_OUTPUT', 'json')
        result = lager(*prefix, 'scope', 'scope1', 'acquire', '--box', 'bench-a')
        assert result.exit_code == 0, result.output
        assert _json_lines(result.stdout) == [{
            'netname': 'scope1', 'action': 'get_acquire',
            'message': 'Acquisition normal', 'value': 'normal'}]
        assert _json_lines(result.stderr) == [{'warning': {
            'message': '[WARNING] count ignored in normal mode', 'fixes': []}}]

    def test_text_mode_keeps_the_ok_line(self, lager, scope_box):
        result = lager('scope', 'scope1', 'acquire', '--box', 'bench-a')
        assert result.exit_code == 0
        assert result.stdout.strip() == '[OK] Acquisition normal'
        assert '[WARNING] count ignored in normal mode' in result.stderr


class TestDacValue:
    """A bad dac value is a usage error (exit 2) checked on the CLI, before
    anything reaches the box, and a negative number is a value, not an
    option."""

    @pytest.fixture
    def dac_box(self, fake_box):
        fake_box.net('dac1', 'dac')
        return fake_box

    @pytest.mark.parametrize('value,problem', [
        ('99', 'between 0.0 and 5.0 V, got 99 V'),
        ('-0.5', 'got -0.5 V'),
        ('-2.26e-05', 'got -2.26e-05 V'),
        ('abc', "'abc' is not a valid voltage value"),
        ('--jsno', 'No such option: --jsno'),
    ])
    def test_bad_value_exits_usage(self, lager, dac_box, value, problem):
        result = lager('--output', 'json', 'dac', 'dac1', value, '--box', 'bench-a')
        assert result.exit_code == exit_codes.USAGE
        env = _envelope(result.stderr)
        assert env['code'] == 'usage'
        assert problem in env['problem']
        assert dac_box.posts == []

    def test_a_reading_just_below_zero_suggests_zero(self, lager, dac_box):
        result = lager('--output', 'json', 'dac', 'dac1', '-2.26e-05', '--box', 'bench-a')
        env = _envelope(result.stderr)
        assert 'set 0 instead' in env['cause']
        assert env['fixes'] == ['lager dac [NET_NAME] 0 --box <BOX>']

    def test_text_mode_error_line(self, lager, dac_box):
        result = lager('dac', 'dac1', '99', '--box', 'bench-a')
        assert result.exit_code == exit_codes.USAGE
        assert 'Error: Voltage must be between 0.0 and 5.0 V, got 99 V' in result.stderr

    def test_negative_value_is_refused_by_read_only(self, lager, dac_box, monkeypatch):
        monkeypatch.setenv('LAGER_READ_ONLY', '1')
        result = lager('--output', 'json', 'dac', 'dac1', '-0.5', '--box', 'bench-a')
        assert result.exit_code == exit_codes.READ_ONLY
        assert dac_box.posts == []

    def test_in_range_value_is_sent(self, lager, dac_box):
        dac_box.answer = lambda url, body: {'success': True, 'value': 1.0}
        result = lager('dac', 'dac1', '1.0', '--box', 'bench-a', '--json')
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)['voltage'] == 1.0
        assert dac_box.last['params'] == {'value': 1.0}


class TestNotFoundFixes:
    def test_missing_net_with_others_suggests_the_net_list(self, monkeypatch):
        import cli.core.net_helpers as nh
        monkeypatch.setattr(nh, 'fetch_nets_checked',
                            lambda box: ([{'name': 'psu1', 'role': 'power-supply'}], True))
        output.set_mode('json')

        @click.command()
        @click.pass_context
        def cmd(ctx):
            nh.validate_net_exists(ctx, '10.0.0.1', 'psu9', 'power-supply')

        env = _envelope(CliRunner().invoke(cmd, []).stderr)
        assert env['fixes'] == ['lager nets --box 10.0.0.1 --json']

    def test_unreachable_suggests_hello(self, monkeypatch):
        import cli.core.net_helpers as nh
        monkeypatch.setattr(nh, 'fetch_nets_checked', lambda box: ([], False))
        output.set_mode('json')

        @click.command()
        @click.pass_context
        def cmd(ctx):
            nh.validate_net_exists(ctx, '10.0.0.1', 'psu9', 'power-supply')

        env = _envelope(CliRunner().invoke(cmd, []).stderr)
        assert env['fixes'] == ['lager hello --box 10.0.0.1']


class TestLockRequestToADeadBox:
    """With unreachable_exits (net commands), a box that will not accept a
    connection ends the command at the lock request with exit 4. A slow
    reply, or a caller without the flag, carries on unlocked as before."""

    def _lock(self, monkeypatch, exc, **kwargs):
        import requests
        import cli.box_storage as bs

        def fail(*a, **k):
            raise exc
        monkeypatch.setattr(requests, 'get', fail)
        monkeypatch.setattr(requests, 'post', fail)
        monkeypatch.setattr(bs, '_gateway_kwargs', lambda ip: {})

        @click.command()
        def cmd():
            click.echo(repr(bs.acquire_box_lock('192.0.2.1', 'bench-a', 'me', **kwargs)))

        return CliRunner().invoke(cmd, [])

    def test_connect_failure_exits_unreachable(self, monkeypatch):
        import requests
        output.set_mode('json')
        result = self._lock(monkeypatch, requests.ConnectTimeout('no route'),
                            unreachable_exits=True)
        assert result.exit_code == exit_codes.UNREACHABLE
        env = _envelope(result.stderr)
        assert env['problem'] == "cannot reach box 'bench-a' at 192.0.2.1."
        assert env['fixes'] == ['lager hello --box bench-a']

    def test_read_timeout_carries_on(self, monkeypatch):
        import requests
        output.set_mode('json')
        result = self._lock(monkeypatch, requests.ReadTimeout('slow'),
                            unreachable_exits=True)
        assert result.exit_code == 0
        assert "('unreachable', None)" in result.stdout
        (line,) = _json_lines(result.stderr)
        assert 'did not answer the lock request' in line['warning']['message']

    def test_without_the_flag_carries_on(self, monkeypatch):
        import requests
        result = self._lock(monkeypatch, requests.ConnectionError('refused'))
        assert result.exit_code == 0
        assert "('unreachable', None)" in result.stdout
        assert 'Warning:' in result.stderr


class TestVersionSkewInJsonMode:
    def test_skew_warning_is_one_json_line(self, monkeypatch, capsys):
        import requests
        import cli.core.version_skew as vs
        import cli.box_storage as bs
        vs.reset_cache_for_tests()
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b'{"version": "0.1.0"}'
        monkeypatch.setattr(vs.requests, 'get', lambda *a, **k: resp)
        monkeypatch.setattr(bs, 'check_gateway_status', lambda r, ip: (r, None))
        monkeypatch.setattr('cli.__version__', '0.67.0')
        output.set_mode('json')
        vs.check_and_warn('192.0.2.1', 'bench-a')
        (line,) = _json_lines(capsys.readouterr().err)
        assert line['warning']['message'].startswith('[warning] Box bench-a is on lager 0.1.0')
        assert line['warning']['fixes'] == ['lager update --box bench-a']
        vs.reset_cache_for_tests()


class TestSafetyInHelp:
    """`--help` ends with the command's safety class, where an agent that
    did not load the skill still reads it."""

    @pytest.mark.parametrize('argv,want', [
        (('usb', 'usb3', 'cycle'), 'Safety: actuate.'),
        (('scope', 'scope1', 'start'), 'Safety: actuate.'),
        (('adc',), 'Safety: read.'),
        (('update',), 'Safety: admin.'),
        (('terminal',), 'Safety: interactive.'),
    ])
    def test_class_line(self, lager, argv, want):
        result = lager(*argv, '--help')
        assert result.exit_code == 0
        assert want in ' '.join(result.stdout.split())

    def test_note_follows_the_class(self, lager):
        text = ' '.join(lager('usb', 'usb3', 'cycle', '--help').stdout.split())
        assert 'ask even when the human asked for it' in text

    def test_the_hook_is_removed_afterwards(self, lager):
        before = click.Command.format_help
        lager('adc', '--help')
        assert click.Command.format_help is before


def test_not_found_fix_names_the_box_as_given(lager, fake_box):
    fake_box.net('adc1', 'adc')
    result = lager('--output', 'json', 'adc', 'nosuch', '--box', 'bench-a')
    assert result.exit_code == exit_codes.NOT_FOUND
    assert _envelope(result.stderr)['fixes'] == ['lager nets --box bench-a --json']


def test_actuate_help_line_allows_the_direct_request(lager):
    text = ' '.join(lager('dac', '--help').stdout.split())
    assert 'unless the human asked for this exact action' in text
