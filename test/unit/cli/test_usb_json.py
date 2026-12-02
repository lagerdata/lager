# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager usb` in JSON output mode (#930).

Each subcommand prints one JSON object on success: the box's own result
plus the net, the action and the message. A failure is the error envelope on
stderr, with nothing on stdout, and an exit code that names it: a hub the box
cannot find is not_found (3), a box image without the route is
not_supported (9), a box that does not answer is unreachable (4) or timeout
(5). `--json` on the command does the same without JSON mode.
"""

import json

import pytest
import requests

from cli import exit_codes


@pytest.fixture
def hub(fake_box):
    fake_box.net('usb1', 'usb', instrument='acroname')
    fake_box.answer = lambda url, body: {'success': True, 'message': "USB port 'usb1' enabled",
                                         'enabled': True}
    return fake_box


def _envelope(result):
    assert result.stdout == '', result.stdout
    (line,) = result.stderr.strip().splitlines()
    return json.loads(line)['error']


@pytest.mark.parametrize('how', [['--output', 'json'], []])
def test_state_is_one_object(lager, hub, how):
    tail = [] if how else ['--json']
    result = lager(*how, 'usb', 'usb1', 'state', *tail, '--box', 'bench-a')
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        'netname': 'usb1', 'action': 'state', 'enabled': True,
        'message': "USB port 'usb1' enabled"}
    assert result.stderr == ''


def test_text_mode_is_unchanged(lager, hub):
    result = lager('usb', 'usb1', 'state', '--box', 'bench-a')
    assert result.exit_code == 0
    assert result.stdout == "[OK] USB port 'usb1' enabled\n"


def test_the_listing_is_one_object(lager, hub):
    result = lager('--output', 'json', 'usb', '--box', 'bench-a')
    assert result.exit_code == 0, result.output
    assert [n['name'] for n in json.loads(result.stdout)['nets']] == ['usb1']


def test_a_local_json_flag_lists_as_json_too(lager, hub):
    result = lager('usb', '--json', '--box', 'bench-a')
    assert result.exit_code == 0, result.output
    assert [n['name'] for n in json.loads(result.stdout)['nets']] == ['usb1']


@pytest.mark.parametrize('status, body, code', [
    (404, {'success': False, 'error': 'device-not-found: no hub',
           'reason_detail': 'sysfs: nothing'}, exit_codes.NOT_FOUND),
    (404, {}, exit_codes.NOT_SUPPORTED),
    (409, {'success': False, 'error': 'port-state: Acroname error code 12'},
     exit_codes.FAILURE),
    (504, {'success': False, 'error': 'hub timed out'}, exit_codes.TIMEOUT),
])
def test_a_box_refusal_is_an_envelope(lager, hub, status, body, code):
    hub.answer = lambda url, b: body
    hub.status = status
    result = lager('--output', 'json', 'usb', 'usb1', 'state', '--box', 'bench-a')
    assert result.exit_code == code
    env = _envelope(result)
    assert env['code'] == exit_codes.name_for(code)
    if body.get('reason_detail'):
        assert env['cause'] == 'sysfs: nothing'


@pytest.mark.parametrize('exc, code', [
    (requests.ConnectionError('refused'), exit_codes.UNREACHABLE),
    (requests.ReadTimeout('slow'), exit_codes.TIMEOUT),
])
def test_a_box_that_does_not_answer_is_an_envelope(lager, hub, monkeypatch, exc, code):
    def fail(*a, **k):
        raise exc
    monkeypatch.setattr('requests.post', fail)
    result = lager('--output', 'json', 'usb', 'usb1', 'state', '--box', 'bench-a')
    assert result.exit_code == code
    assert _envelope(result)['code'] == exit_codes.name_for(code)


def test_a_cycle_whose_device_did_not_return_is_an_envelope(lager, hub):
    hub.answer = lambda url, b: {'success': True, 'outcome': 'not_reconnected',
                                 'message': 'the device did not come back'}
    result = lager('--output', 'json', 'usb', 'usb1', 'cycle', '--box', 'bench-a')
    assert result.exit_code == exit_codes.FAILURE
    env = _envelope(result)
    assert env['problem'] == 'the device did not come back'
    assert env['fixes'] == ['lager usb usb1 state --box 192.0.2.10']


def test_a_command_s_own_click_exception_is_an_envelope_in_json_mode(lager, monkeypatch):
    """Any ClickException a command raises, not only LagerError."""
    import click
    from cli.main import cli

    @cli.command(name='raises-click-exception', hidden=True)
    def raises():
        raise click.ClickException('the download failed')
    try:
        result = lager('--output', 'json', 'raises-click-exception')
        assert result.exit_code == 1
        env = _envelope(result)
        assert env['problem'] == 'the download failed'
        text = lager('raises-click-exception')
        assert text.stderr == 'Error: the download failed\n'
    finally:
        cli.commands.pop('raises-click-exception', None)
