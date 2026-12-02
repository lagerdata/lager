# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""A read checks the box lock and does not take it.

`resolve_box_locked` serves every net command. It asks the safety table for
the class of the call (with its parsed parameters, so `supply voltage NET`
with no value is a read) and, for a read, only checks the lock: another
holder's lock still refuses it (exit 6), and a box that does not accept the
connection still ends it at once (exit 4). An actuate call takes the lock as
before.
"""

import json

import pytest
import requests

from cli import exit_codes, output


@pytest.fixture
def locks(fake_box, monkeypatch):
    """Turn auto-locking back on and record what resolve_box_locked does."""
    import cli.box_storage as bs
    monkeypatch.delenv('LAGER_AUTO_LOCK_DISABLE', raising=False)
    calls = {'resolve': [], 'acquire': []}

    def resolve(ctx, name=None, *a, **k):
        calls['resolve'].append(k)
        return (fake_box.IP, 'bench-a')

    def acquire(*a, **k):
        calls['acquire'].append(a)
        return lambda: None

    monkeypatch.setattr(bs, 'resolve_and_validate_box_with_name', resolve)
    monkeypatch.setattr(bs, 'auto_lock_acquire_for_command', acquire)
    fake_box.net('supply1', 'power-supply', instrument='rigol_dp800')
    fake_box.net('adc1', 'adc', instrument='labjack_t7')
    fake_box.net('uart1', 'uart')
    fake_box.answer = lambda url, body: {'success': True, 'value': 1.0,
                                         'message': 'done'}
    return calls


@pytest.mark.parametrize('argv', [
    ['adc', 'adc1'],
    ['supply', 'supply1', 'voltage'],
    ['supply', 'supply1', 'current'],
    ['supply', 'supply1', 'state'],
])
def test_a_read_checks_the_lock_and_does_not_take_it(lager, locks, argv):
    lager(*argv, '--box', 'bench-a')
    assert locks['acquire'] == []
    assert locks['resolve'] == [{'unreachable_exits': True}]


@pytest.mark.parametrize('argv', [
    ['supply', 'supply1', 'voltage', '3.3', '--yes'],
    ['supply', 'supply1', 'current', '0.5', '--yes'],
    ['supply', 'supply1', 'enable', '--yes'],
])
def test_an_actuate_call_takes_the_lock(lager, locks, argv):
    lager(*argv, '--box', 'bench-a')
    assert len(locks['acquire']) == 1
    assert locks['acquire'][0][2] == 'supply'


def test_with_auto_lock_disabled_nothing_is_checked_or_taken(lager, locks, monkeypatch):
    monkeypatch.setenv('LAGER_AUTO_LOCK_DISABLE', '1')
    lager('adc', 'adc1', '--box', 'bench-a')
    lager('supply', 'supply1', 'voltage', '3.3', '--yes', '--box', 'bench-a')
    assert locks['acquire'] == []
    assert locks['resolve'] == [{}, {}]


class TestIsReadCall:
    def _ctx(self, *names, **params):
        import click
        root = click.Context(click.Group('lager'))
        ctx = root
        for name in names:
            ctx = click.Context(click.Command(name), parent=ctx)
        ctx.params = params
        return ctx

    def test_a_read(self):
        from cli.core.net_helpers import is_read_call
        assert is_read_call(self._ctx('adc'))

    def test_a_set_or_read_command_without_a_value_reads(self):
        from cli.core.net_helpers import is_read_call
        assert is_read_call(self._ctx('supply', 'voltage', value=None))
        assert not is_read_call(self._ctx('supply', 'voltage', value=3.3))

    def test_a_read_with_an_actuating_flag_does_not(self):
        from cli.core.net_helpers import is_read_call
        assert is_read_call(self._ctx('uart'))
        assert not is_read_call(self._ctx('uart', send='hi'))

    def test_an_unknown_command_is_not_a_read(self):
        from cli.core.net_helpers import is_read_call
        assert not is_read_call(self._ctx('no-such-command'))
        assert not is_read_call(self._ctx())


class TestLockCheck:
    """`_check_box_lock` with unreachable_exits, as a read calls it."""

    def _check(self, monkeypatch, reply=None, exc=None, **kwargs):
        import click
        from click.testing import CliRunner
        import cli.box_storage as bs

        def get(url, **k):
            if exc is not None:
                raise exc
            resp = requests.Response()
            resp.status_code = 200
            resp._content = json.dumps(reply).encode()
            return resp
        monkeypatch.setattr(requests, 'get', get)
        monkeypatch.setattr(bs, '_gateway_kwargs', lambda ip: {})
        monkeypatch.setattr(bs, '_check_gateway', lambda resp, ip, **k: resp)
        monkeypatch.setattr(bs, '_lock_held_by_self', lambda user: user == 'me')

        @click.command()
        def cmd():
            bs._check_box_lock('192.0.2.1', 'bench-a', **kwargs)
            click.echo('ran')

        return CliRunner().invoke(cmd, [])

    def test_another_holder_refuses_with_exit_6(self, monkeypatch):
        output.set_mode('json')
        result = self._check(monkeypatch, {'locked': True, 'user': 'other'},
                             unreachable_exits=True)
        assert result.exit_code == exit_codes.LOCKED
        assert result.stdout == ''
        env = json.loads(result.stderr.strip().splitlines()[-1])['error']
        assert env['problem'].startswith("Box 'bench-a' is locked by")

    def test_own_lock_passes(self, monkeypatch):
        result = self._check(monkeypatch, {'locked': True, 'user': 'me'},
                             unreachable_exits=True)
        assert result.exit_code == 0
        assert result.stdout == 'ran\n'

    def test_no_lock_passes(self, monkeypatch):
        result = self._check(monkeypatch, {'locked': False},
                             unreachable_exits=True)
        assert result.exit_code == 0

    def test_unreachable_exits_4(self, monkeypatch):
        output.set_mode('json')
        result = self._check(monkeypatch, exc=requests.ConnectTimeout('no route'),
                             unreachable_exits=True)
        assert result.exit_code == exit_codes.UNREACHABLE
        env = json.loads(result.stderr.strip())['error']
        assert env['problem'] == "cannot reach box 'bench-a' at 192.0.2.1."
        assert env['fixes'] == ['lager hello --box bench-a']

    def test_a_slow_reply_carries_on(self, monkeypatch):
        result = self._check(monkeypatch, exc=requests.ReadTimeout('slow'),
                             unreachable_exits=True)
        assert result.exit_code == 0

    def test_without_the_flag_unreachable_carries_on(self, monkeypatch):
        result = self._check(monkeypatch, exc=requests.ConnectionError('refused'))
        assert result.exit_code == 0

    def test_the_read_only_note_is_json_in_json_mode(self, monkeypatch):
        output.set_mode('json')
        result = self._check(monkeypatch, {'locked': True, 'user': 'other'},
                             read_only=True)
        assert result.exit_code == 0
        (line,) = result.stderr.strip().splitlines()
        assert 'is locked by' in json.loads(line)['warning']['message']


def test_a_long_read_that_asks_to_hold_takes_the_lock(fake_box, locks):
    import click
    from click.testing import CliRunner
    from cli.core.net_helpers import resolve_box_locked

    @click.group()
    def root():
        pass

    @root.command(name='adc')
    @click.pass_context
    def adc(ctx):
        resolve_box_locked(ctx, 'bench-a', 'adc', hold=True)

    assert CliRunner().invoke(root, ['adc']).exit_code == 0
    assert [a[2] for a in locks['acquire']] == ['adc']
