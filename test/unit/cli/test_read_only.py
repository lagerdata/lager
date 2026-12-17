# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`LAGER_READ_ONLY=1`: lager runs only the commands that read.

Every other command, including `lager python` and any command the safety
table does not know, exits 10 (`read_only`) before it reaches the box.
"""

import json

import click
import pytest

from cli import exit_codes
from cli.agent import read_only, safety


@pytest.fixture
def ro(monkeypatch):
    monkeypatch.setenv('LAGER_READ_ONLY', '1')


def _envelope(text):
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, text
    return json.loads(lines[0])['error']


# ---------------------------------------------------------------------------
# The class of one call
# ---------------------------------------------------------------------------

class TestClassifyCall:
    def test_a_read_stays_a_read(self):
        assert safety.classify_call('hello', {}) == safety.READ

    def test_supply_voltage_with_no_value_reads(self):
        params = {'value': None, 'ocp': None, 'ovp': None, 'yes': False}
        assert safety.classify_call('supply voltage', params) == safety.READ

    @pytest.mark.parametrize('given', [{'value': '3.3'}, {'ocp': 0.5}, {'ovp': 4.0}])
    def test_supply_voltage_with_a_value_actuates(self, given):
        params = {'value': None, 'ocp': None, 'ovp': None, **given}
        assert safety.classify_call('supply voltage', params) == safety.ACTUATE

    def test_uart_reads(self):
        params = {'send': None, 'interactive': False, 'force': False, 'duration': 5}
        assert safety.classify_call('uart', params) == safety.READ

    @pytest.mark.parametrize('given', [{'send': 'version'}, {'interactive': True}, {'force': True}])
    def test_uart_that_writes_or_takes_over_actuates(self, given):
        params = {'send': None, 'interactive': False, 'force': False, **given}
        assert safety.classify_call('uart', params) == safety.ACTUATE

    def test_unknown_is_none(self):
        assert safety.classify_call('no such command', {}) is None

    @pytest.mark.parametrize('given', [{}, {'no_halt': True, 'no_reset': True}])
    def test_debug_memrd_actuates(self, given):
        """memrd can halt the target, and on a DA1469x reset it (a reboot),
        so it is never a plain read, whatever its options."""
        params = {'halt': False, 'no_halt': False, 'no_reset': False, **given}
        assert safety.classify('debug memrd') == safety.ACTUATE
        assert safety.classify_call('debug memrd', params) == safety.ACTUATE
        assert 'reboots the DUT' in safety.NOTES['debug memrd']

    def test_uart_note_says_a_read_holds_the_port(self):
        assert safety.classify('uart') == safety.READ
        assert 'holds the port' in safety.NOTES['uart']

    # Set-or-read commands: the box only queries when the value is left out.
    SET_OR_READ = [
        ('dac', 'voltage', '1.2'),
        ('battery batt-empty', 'value', '3.0'),
        ('battery batt-full', 'value', '4.2'),
        ('battery capacity', 'value', '2'),
        ('battery current-limit', 'value', '1'),
        ('battery ocp', 'value', '2'),
        ('battery ovp', 'value', '4.5'),
        ('battery soc', 'value', '80'),
        ('battery voc', 'value', '3.7'),
        ('battery mode', 'mode_type', 'static'),
        ('battery model', 'partnumber', '18650'),
        ('eload cc', 'value', 0.5),
        ('eload cv', 'value', 3.3),
        ('eload cr', 'value', 10.0),
        ('eload cp', 'value', 1.0),
        ('scope acquire', 'mode', 'average'),
        ('scope roll', 'mode', 'on'),
        ('scope trigger holdoff', 'seconds', 0.001),
    ]

    @pytest.mark.parametrize('path, param, value', SET_OR_READ)
    def test_set_or_read_with_no_value_reads(self, path, param, value):
        assert safety.classify(path) == safety.ACTUATE
        assert safety.classify_call(path, {param: None}) == safety.READ

    @pytest.mark.parametrize('path, param, value', SET_OR_READ)
    def test_set_or_read_with_a_value_actuates(self, path, param, value):
        assert safety.classify_call(path, {param: value}) == safety.ACTUATE

    def test_scope_acquire_count_alone_is_not_a_read(self):
        # `acquire --count 64` with no mode errors before acting; still not a read.
        assert safety.classify_call('scope acquire', {'mode': None, 'count': 64}) == safety.ACTUATE

    @pytest.mark.parametrize('path', ['solar irradiance', 'solar resistance'])
    def test_solar_with_no_value_still_actuates(self, path):
        # The box's solar adapter turns PV mode on before every read.
        assert path not in safety.READS_WITHOUT
        assert safety.classify_call(path, {'value': None}) == safety.ACTUATE


def test_the_argument_rules_name_real_parameters():
    """A renamed option must not silently turn a write into a read."""
    from cli.main import cli
    ctx = click.Context(cli)

    def command(path):
        cmd = cli
        for name in path.split():
            cmd = cmd.get_command(ctx, name)
        return cmd

    for table, cls in ((safety.READS_WITHOUT, safety.ACTUATE), (safety.ACTUATES_WITH, safety.READ)):
        for path, names in table.items():
            assert safety.classify(path) == cls, path
            params = {p.name for p in command(path).params}
            assert set(names) <= params, (path, set(names) - params)


# ---------------------------------------------------------------------------
# Through the CLI
# ---------------------------------------------------------------------------

class TestRefused:
    def test_an_actuate_command_exits_10_and_sends_nothing(self, lager, fake_box, ro):
        fake_box.net('supply1', 'power-supply')
        result = lager('--output', 'json', 'supply', 'supply1', 'enable', '--box', 'bench-a', '--yes')
        assert result.exit_code == exit_codes.READ_ONLY
        assert result.stdout == ''
        error = _envelope(result.stderr)
        assert error['code'] == 'read_only'
        assert error['problem'] == 'Not allowed while LAGER_READ_ONLY is set: lager supply enable'
        assert fake_box.posts == [] and fake_box.gets == []

    def test_the_only_fix_is_to_ask_a_human(self, lager, fake_box, ro):
        """An agent reads `fixes` as next steps. It must not find a way around
        the setting there: no "unset", no other route."""
        fake_box.net('supply1', 'power-supply')
        result = lager('--output', 'json', 'supply', 'supply1', 'enable', '--box', 'bench-a', '--yes')
        fixes = _envelope(result.stderr)['fixes']
        assert fixes == ['Ask a human to run this command in their own shell, '
                         'where LAGER_READ_ONLY is not set.']
        assert not any('unset' in fix.lower() for fix in fixes)

    def test_text_mode_says_why(self, lager, fake_box, ro):
        result = lager('gpo', 'gpio1', '1', '--box', 'bench-a')
        assert result.exit_code == exit_codes.READ_ONLY
        assert 'LAGER_READ_ONLY' in result.stderr
        assert fake_box.posts == []

    def test_python_is_refused(self, lager, fake_box, ro, tmp_path):
        script = tmp_path / 'test.py'
        script.write_text('print("hi")\n')
        result = lager('python', str(script), '--box', 'bench-a')
        assert result.exit_code == exit_codes.READ_ONLY
        assert fake_box.execs == []

    def test_debug_memrd_is_refused(self, lager, fake_box, ro):
        fake_box.net('debug1', 'debug')
        result = lager('debug', 'debug1', 'memrd', '0x20000000', '4', '--box', 'bench-a')
        assert result.exit_code == exit_codes.READ_ONLY
        assert fake_box.posts == []

    def test_a_supply_value_is_refused(self, lager, fake_box, ro):
        result = lager('supply', 'supply1', 'voltage', '3.3', '--box', 'bench-a', '--yes')
        assert result.exit_code == exit_codes.READ_ONLY
        assert fake_box.posts == []

    def test_uart_send_names_the_option(self, lager, fake_box, ro):
        result = lager('--output', 'json', 'uart', 'uart1', '--send', 'reboot',
                       '--duration', '2', '--box', 'bench-a')
        assert result.exit_code == exit_codes.READ_ONLY
        assert _envelope(result.stderr)['problem'].endswith('lager uart --send')

    def test_an_interactive_command_is_refused(self, lager, ro):
        assert lager('terminal').exit_code == exit_codes.READ_ONLY

    def test_an_admin_command_is_refused(self, lager, ro):
        assert lager('defaults', 'delete-all', '--yes').exit_code == exit_codes.READ_ONLY


class TestAllowed:
    def test_a_read_runs(self, lager, ro):
        result = lager('defaults', '--json')
        assert result.exit_code == 0
        assert isinstance(json.loads(result.stdout), dict)

    def test_dac_with_no_value_reads_the_box(self, lager, fake_box, ro):
        fake_box.net('dac1', 'dac')
        fake_box.answer = lambda url, body: {'success': True, 'value': 1.25, 'message': '1.25 V'}
        result = lager('--output', 'json', 'dac', 'dac1', '--box', 'bench-a')
        assert result.exit_code == 0, result.output
        assert fake_box.last['action'] == 'read'

    def test_dac_with_a_value_is_still_refused(self, lager, fake_box, ro):
        fake_box.net('dac1', 'dac')
        result = lager('--output', 'json', 'dac', 'dac1', '1.25', '--box', 'bench-a')
        assert result.exit_code == exit_codes.READ_ONLY
        assert fake_box.posts == []

    def test_eload_mode_with_no_value_reads_the_box(self, lager, fake_box, ro):
        fake_box.net('eload1', 'eload')
        fake_box.answer = lambda url, body: {'success': True, 'value': 0.5, 'message': '0.5'}
        result = lager('--output', 'json', 'eload', 'eload1', 'cc', '--box', 'bench-a')
        assert result.exit_code == 0, result.output
        assert fake_box.last['action'] == 'cc' and fake_box.last['params'] == {}

    def test_supply_voltage_with_no_value_reaches_the_box(self, lager, fake_box, ro):
        # A missing net is the box's answer: the read got past the check.
        result = lager('--output', 'json', 'supply', 'nosuch', 'voltage', '--box', 'bench-a')
        assert result.exit_code == exit_codes.NOT_FOUND

    def test_a_bounded_uart_read_reaches_the_box(self, lager, fake_box, ro, monkeypatch):
        # `lager uart` lists nets from /uart/nets/list, which wraps them.
        real_get = fake_box.get

        def get(url, **kwargs):
            if url.endswith('/uart/nets/list'):
                return fake_box._resp({'nets': []})
            return real_get(url, **kwargs)
        monkeypatch.setattr('requests.get', get)
        result = lager('--output', 'json', 'uart', 'nosuch', '--duration', '2', '--box', 'bench-a')
        assert result.exit_code == exit_codes.NOT_FOUND

    def test_help_on_a_refused_command_still_works(self, lager, ro):
        result = lager('supply', 'supply1', 'enable', '--help')
        assert result.exit_code == 0
        assert 'Usage:' in result.output

    def test_a_group_with_no_subcommand_is_checked_as_itself(self, lager, ro):
        # `lager defaults` lists the defaults; it is a read.
        assert lager('defaults').exit_code == 0


class TestSwitch:
    @pytest.mark.parametrize('value', ['0', 'false', 'no', ''])
    def test_off_values_do_not_enforce(self, lager, fake_box, monkeypatch, value):
        monkeypatch.setenv('LAGER_READ_ONLY', value)
        fake_box.net('supply1', 'power-supply')
        result = lager('--output', 'json', 'supply', 'supply1', 'enable', '--box', 'bench-a')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED

    def test_unset_does_not_enforce(self, lager, fake_box, monkeypatch):
        monkeypatch.delenv('LAGER_READ_ONLY', raising=False)
        fake_box.net('supply1', 'power-supply')
        result = lager('--output', 'json', 'supply', 'supply1', 'enable', '--box', 'bench-a')
        assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED

    def test_the_guard_restores_click(self, lager, ro):
        before = click.Command.invoke
        lager('terminal')
        assert click.Command.invoke is before


def test_an_unclassified_command_is_refused():
    """A command the table does not know (a custom driver) is not a read."""
    root = click.Group('lager')
    cmd = click.Command('mystery', callback=lambda: None)
    ctx = click.Context(cmd, parent=click.Context(root), info_name='mystery')
    with pytest.raises(Exception) as info:
        read_only.check(ctx)
    assert info.value.exit_code == exit_codes.READ_ONLY
