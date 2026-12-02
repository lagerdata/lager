# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The sign-in token in a viewer link stays out of output nobody reads live.

A viewer link for an access-gated box carries the user's sign-in token in its
query string. Anyone who holds the link can use the box until the token
expires. Output that is piped, parsed as JSON, or run with
LAGER_NONINTERACTIVE ends up in agent transcripts and CI logs, so there the
CLI prints the bare link and opens the browser with the token instead.

Every command that builds a viewer link runs here against every kind of
gate (stored sign-in, pinned LAGER_GATEWAY_TOKEN, no sign-in, ungated) and
every kind of output (terminal, pipe, JSON mode, LAGER_NONINTERACTIVE).
"""

from __future__ import annotations

import json
from importlib import import_module
from unittest import mock

import pytest

W = import_module('test.unit.cli.test_webcam_command')
S = import_module('test.unit.cli.test_scope_bench_commands')
webcam_mod = W.webcam_mod

TOKEN = 'SECRET-tok'
PINNED = 'SECRET-pinned'

GATES = ('stored', 'pinned', 'no-login', 'ungated')
MODES = ('terminal', 'pipe', 'json', 'noninteractive')


def _set_gate(monkeypatch, gate, terminal):
    monkeypatch.setattr('cli.output.stdout_is_tty', lambda: terminal)
    if gate == 'ungated':
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        return None
    token = {'stored': TOKEN, 'pinned': PINNED, 'no-login': None}[gate]
    W._gate(monkeypatch, token=token, terminal=terminal)
    if gate == 'pinned':
        monkeypatch.setenv('LAGER_GATEWAY_TOKEN', PINNED)
    return token


def _set_mode(monkeypatch, mode):
    monkeypatch.delenv('LAGER_OUTPUT', raising=False)
    monkeypatch.delenv('LAGER_NONINTERACTIVE', raising=False)
    if mode == 'json':
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
    elif mode == 'noninteractive':
        monkeypatch.setenv('LAGER_NONINTERACTIVE', '1')
    return mode == 'terminal'


@pytest.fixture
def browser(monkeypatch):
    opened = []
    monkeypatch.setattr('webbrowser.open', lambda url: opened.append(url) or True)
    return opened


def _webcam(args):
    """Run `lager webcam ...` with one running stream on box 10.0.0.5."""
    value = {'running': True, 'url': 'http://10.0.0.5:8086/', 'port': 8086,
             'video_device': '/dev/video0'}

    def fake_post(ctx, box_addr, net, action, **kw):
        return {'message': 'ok', 'value': dict(value)}

    with mock.patch.object(webcam_mod, 'post_net_command', side_effect=fake_post), \
         mock.patch.object(webcam_mod, '_get_box_ip_address', return_value='10.0.0.5'), \
         mock.patch.object(webcam_mod, '_list_webcam_nets',
                           return_value=[{'name': 'cam1'}]), \
         mock.patch('cli.box_storage.get_lager_user', return_value='alice'):
        result, output = W._invoke(args)
    assert result.exit_code == 0, output
    return output


WEBCAM_CASES = {
    'start': ['cam1', 'start', '--box', 'bench'],
    'start --open': ['cam1', 'start', '--open', '--box', 'bench'],
    'url': ['url', '--box', 'bench'],
    'url --open': ['url', '--open', '--box', 'bench'],
    'start-all': ['start-all', '--box', 'bench'],
    'start-all --open': ['start-all', '--open', '--box', 'bench'],
}


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('gate', GATES)
@pytest.mark.parametrize('case', sorted(WEBCAM_CASES))
def test_webcam_prints_the_token_only_on_a_terminal(monkeypatch, browser, case, gate, mode):
    terminal = _set_mode(monkeypatch, mode)
    token = _set_gate(monkeypatch, gate, terminal)
    output = _webcam(WEBCAM_CASES[case])

    if token and terminal:
        assert f'token={token}' in output
    else:
        assert 'SECRET' not in output
        assert 'token=' not in output
    if token and not terminal:
        # The bare link, and a way to open it signed in.
        assert 'http://10.0.0.5:8086/' in output
        if '--open' not in case:
            assert '--open' in output
    if '--open' in case:
        # The browser always gets a link that works.
        expected = 'http://10.0.0.5:8086/' + (f'?token={token}' if token else '')
        assert browser and set(browser) == {expected}
    else:
        assert browser == []


def _scope(args, json_reply=False):
    reply = (json.dumps({'status': 'success', 'message': 'Streaming started'}).encode()
             + b'\n') if json_reply else b'Streaming started\n'
    result, _, _ = S._run(args, nets=S.NETS, script=(reply, b'', 0))
    assert result.exit_code == 0, result.output
    try:
        stderr = result.stderr
    except ValueError:
        stderr = ''
    return result.stdout, result.stdout + stderr


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('gate', GATES)
def test_scope_stream_start_prints_the_token_only_on_a_terminal(monkeypatch, browser,
                                                                gate, mode):
    terminal = _set_mode(monkeypatch, mode)
    token = _set_gate(monkeypatch, gate, terminal)
    stdout, output = _scope(['pico1', 'stream', 'start', '--box', 'bench'],
                            json_reply=(mode == 'json'))
    if token and terminal:
        assert f'token={token}' in output
    else:
        assert 'SECRET' not in output
        assert 'token=' not in output
    if mode == 'json':
        payload = json.loads(stdout)
        assert payload['visualization_url'] == 'http://1.2.3.4:9000/scope'
        assert ('sign_in' in payload) == (gate != 'ungated')
    elif token and not terminal:
        assert 'stream web' in output
    assert browser == []


@pytest.mark.parametrize('gate', GATES)
def test_scope_stream_start_local_json_never_carries_the_token(monkeypatch, browser, gate):
    # A local --json on a terminal: still JSON, still parsed by something.
    _set_mode(monkeypatch, 'terminal')
    _set_gate(monkeypatch, gate, terminal=True)
    stdout, output = _scope(['pico1', 'stream', 'start', '--json', '--box', 'bench'],
                            json_reply=True)
    assert 'SECRET' not in output
    assert json.loads(stdout)['visualization_url'] == 'http://1.2.3.4:9000/scope'


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('gate', GATES)
def test_scope_stream_web_opens_signed_in_and_prints_the_token_only_on_a_terminal(
        monkeypatch, browser, gate, mode):
    terminal = _set_mode(monkeypatch, mode)
    token = _set_gate(monkeypatch, gate, terminal)
    _stdout, output = _scope(['pico1', 'stream', 'web', '--box', 'bench'])
    if token and terminal:
        assert f'token={token}' in output
    else:
        assert 'SECRET' not in output
        assert 'token=' not in output
    expected = 'http://1.2.3.4:9000/scope' + (f'?token={token}' if token else '')
    assert browser == [expected]


def test_a_failed_browser_on_a_pipe_does_not_point_at_the_bare_link(monkeypatch):
    _set_mode(monkeypatch, 'pipe')
    _set_gate(monkeypatch, 'stored', terminal=False)
    monkeypatch.setattr('webbrowser.open', lambda url: False)
    _stdout, output = _scope(['pico1', 'stream', 'web', '--box', 'bench'])
    assert 'open the link above yourself' not in output
    assert 'in a terminal' in output
    assert 'SECRET' not in output


def test_a_launcher_error_that_echoes_the_link_is_redacted(monkeypatch):
    _set_mode(monkeypatch, 'terminal')
    _set_gate(monkeypatch, 'stored', terminal=True)

    def broken(url):
        raise OSError(f"cannot run 'xdg-open {url}'")
    monkeypatch.setattr('webbrowser.open', broken)
    _stdout, output = _scope(['pico1', 'stream', 'web', '--box', 'bench'])
    # The printed link on a terminal has the token once; the error has none.
    assert output.count(TOKEN) == 1
    assert 'token=REDACTED' in output


def test_redact_token():
    assert webcam_mod._redact_token('http://h/?a=1&token=abc.def&b=2 x') == \
        'http://h/?a=1&token=REDACTED&b=2 x'
