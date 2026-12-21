# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The read commands an agent uses to orient itself print one JSON object.

`hello`, `boxes`, `instruments`, `nets`, `supply state`, `battery state`,
`debug status` and `defaults` take `--json`, and every command's own `--json`
also follows the global mode (`--output json`, `LAGER_OUTPUT=json`). Each
test parses stdout with `json.loads`: a stray progress line, prompt, or
update notice there breaks the caller.

`lager debug erase` is the exception that matters: its own `--json` skips the
confirmation, so the global mode must never turn that flag on for it.
"""

import importlib
import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from cli import exit_codes


@pytest.fixture(autouse=True)
def saved_box(fake_box, tmp_path, monkeypatch):
    """Save `bench-a` for real: `hello` and `nets` resolve boxes themselves.

    `lager nets` talks to the box through `requests.request`; route its GETs
    to the same FakeBox so nothing leaves the process.
    """
    (tmp_path / '.lager').write_text(json.dumps(
        {'BOXES': {'bench-a': {'ip': fake_box.IP, 'user': 'benchuser'}}}))

    def request(method, url, **kwargs):
        assert method == 'GET', f'unexpected {method} {url}'
        import requests
        return requests.get(url)
    monkeypatch.setattr('requests.request', request)
    return fake_box


def _json(result):
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert isinstance(body, dict)
    return body


def _answer_gets(box, routes):
    """Make `box.get` answer the given path suffixes, else fall back."""
    fallback = box.get

    def get(url, **kwargs):
        for suffix, payload in routes.items():
            if url.endswith(suffix):
                box.gets.append(url)
                return box._resp(payload)
        return fallback(url, **kwargs)
    return get


# ---------------------------------------------------------------------------
# hello
# ---------------------------------------------------------------------------

@pytest.fixture
def online(fake_box, monkeypatch):
    monkeypatch.setattr('requests.get', _answer_gets(fake_box, {
        '/status': {'version': '0.64.0', 'ref': 'v0.64.0@abc1234'},
        '/hello': {'ok': True},
    }))
    return fake_box


def test_hello_json(lager, online):
    body = _json(lager('hello', '--box', 'bench-a', '--json'))
    assert body == {
        'box': 'bench-a', 'ip': online.IP, 'version': '0.64.0',
        'ref': 'v0.64.0@abc1234', 'ref_kind': 'release',
        'online': True, 'http_status': 200,
        # A box that reports no bench policy (this fake predates it).
        'policy': None,
    }


def test_hello_follows_the_global_mode(lager, online):
    body = _json(lager('--output', 'json', 'hello', '--box', 'bench-a'))
    assert body['online'] is True


def test_hello_text_is_unchanged(lager, online):
    result = lager('hello', '--box', 'bench-a')
    assert 'Box: bench-a' in result.output
    assert 'Version: 0.64.0 (release)' in result.output
    assert 'is online and responding!' in result.output


def test_hello_unreachable_is_an_envelope(lager, fake_box, monkeypatch):
    import requests

    def down(url, **kwargs):
        raise requests.exceptions.ConnectionError('[Errno 61] Connection refused')
    monkeypatch.setattr('requests.get', down)
    result = lager('hello', '--box', 'bench-a', '--json')
    assert result.exit_code == exit_codes.UNREACHABLE
    assert result.stdout == ''
    assert json.loads(result.stderr)['error']['code'] == 'unreachable'


# ---------------------------------------------------------------------------
# boxes
# ---------------------------------------------------------------------------

def test_boxes_json(lager, fake_box, monkeypatch):
    boxes_mod = importlib.import_module('cli.commands.box.boxes')
    monkeypatch.setattr(boxes_mod, 'list_boxes', lambda: {
        'bench-a': {'ip': '192.0.2.10', 'user': 'benchuser'},
        'bench-b': {'ip': '192.0.2.11'},
    })
    monkeypatch.setattr(boxes_mod, '_resolve_auth_headers', lambda boxes: {})

    def probe(name, ip, user, *a, **k):
        if name == 'bench-a':
            return boxes_mod._Row(name, ip, user, '0.64.0', 'current',
                                  locked_by='someone', version_raw='0.64.0')
        return boxes_mod._Row(name, ip, user, '-', 'no response')
    monkeypatch.setattr(boxes_mod, '_probe_box', probe)
    monkeypatch.setattr('cli.box_storage.update_box_version', lambda *a: None)

    for argv in (['boxes', '--json'], ['boxes', 'list', '--json']):
        body = _json(lager(*argv))
        assert body['cli_version']
        a, b = body['boxes']
        assert a == {
            'name': 'bench-a', 'ip': '192.0.2.10', 'user': 'benchuser',
            'version': '0.64.0', 'version_display': '0.64.0', 'status': 'current',
            'reachable': True, 'locked_by': 'someone', 'busy': None,
            'auth_denied': False,
        }
        assert b['reachable'] is False
        assert b['version'] is None
        assert b['user'] == 'lagerdata'


def test_boxes_json_with_no_saved_boxes(lager, fake_box, monkeypatch):
    boxes_mod = importlib.import_module('cli.commands.box.boxes')
    monkeypatch.setattr(boxes_mod, 'list_boxes', lambda: {})
    assert _json(lager('boxes', '--json'))['boxes'] == []


# ---------------------------------------------------------------------------
# instruments
# ---------------------------------------------------------------------------

def test_instruments_json(lager, fake_box, monkeypatch):
    devices = [
        {'name': 'Rigol_DP821', 'address': 'USB0::1::2::A::INSTR',
         'channels': {'supply': ['1', '2']}},
        {'name': 'LabJack_T7', 'address': 'T7-1', 'channels': {}},
        {'name': 'LabJack_T7', 'address': 'T7-1', 'channels': {}},
    ]
    monkeypatch.setattr('requests.get', _answer_gets(fake_box, {'/instruments/list': devices}))
    body = _json(lager('instruments', '--box', 'bench-a', '--json'))
    assert [d['name'] for d in body['instruments']] == ['Rigol_DP821', 'LabJack_T7', 'LabJack_T7']
    assert [d['ambiguous'] for d in body['instruments']] == [False, True, True]
    assert body['instruments'][0]['channels'] == {'supply': ['1', '2']}


# ---------------------------------------------------------------------------
# nets
# ---------------------------------------------------------------------------

def test_nets_json_leaves_out_stored_descriptions(lager, fake_box):
    # The box still stores these for the control plane; the CLI never shows them.
    fake_box.net('VDD', 'power-supply', instrument='rigol_dp800',
                 purpose='Main 3.3 V rail', dut_connection='J1 pin 2',
                 test_hints=['Never above 3.6 V'], tags=['power'], notes='n')
    fake_box.net('dbg', 'debug', instrument='jlink')
    body = _json(lager('nets', '--box', 'bench-a', '--json'))
    vdd = next(n for n in body['nets'] if n['name'] == 'VDD')
    for key in ('purpose', 'dut_connection', 'test_hints', 'tags', 'notes'):
        assert key not in vdd
    assert vdd['role'] == 'power-supply'
    assert {n['name'] for n in body['nets']} == {'VDD', 'dbg'}
    # Named the way `hello --json` names it, with the IP alongside.
    assert body['box'] == 'bench-a'
    assert body['ip'] == fake_box.IP


def test_nets_show_follows_the_global_mode(lager, fake_box):
    fake_box.net('VDD', 'power-supply')
    result = lager('--output', 'json', 'nets', 'show', 'VDD', '--box', 'bench-a')
    assert json.loads(result.stdout)['name'] == 'VDD'


def test_nets_show_missing_is_not_found(lager, fake_box):
    result = lager('nets', 'show', 'nope', '--box', 'bench-a')
    assert result.exit_code == exit_codes.NOT_FOUND
    result = lager('nets', 'show', 'nope', '--box', 'bench-a', '--json')
    assert result.exit_code == exit_codes.NOT_FOUND
    assert json.loads(result.stderr)['error']['code'] == 'not_found'


# ---------------------------------------------------------------------------
# supply / battery state
# ---------------------------------------------------------------------------

STATE = {'enabled': True, 'voltage_set': 3.3, 'current_set': 0.5,
         'voltage': 3.29, 'current': 0.12, 'ocp_limit': None, 'ovp_limit': None,
         'error': None}


@pytest.fixture
def power(fake_box):
    fake_box.net('supply1', 'power-supply', instrument='rigol_dp800')
    fake_box.net('battery1', 'battery', instrument='keithley')
    fake_box.answer = lambda url, body: {'success': True, 'message': 'Channel 1: ON',
                                         'state': STATE}
    return fake_box


def test_supply_state_json_has_the_structured_state(lager, power):
    body = _json(lager('supply', 'supply1', 'state', '--box', 'bench-a', '--json'))
    assert body == {'net': 'supply1', 'action': 'state',
                    'message': 'Channel 1: ON', 'state': STATE}


def test_supply_state_text_is_unchanged(lager, power):
    result = lager('supply', 'supply1', 'state', '--box', 'bench-a')
    assert result.output.strip() == '[OK] Channel 1: ON'


def test_supply_action_in_global_mode_is_json(lager, power):
    body = _json(lager('--output', 'json', 'supply', 'supply1', 'enable',
                       '--box', 'bench-a', '--yes'))
    assert body['action'] == 'enable'


def test_supply_box_error_is_an_envelope(lager, power):
    power.answer = lambda url, body: {'success': False, 'error': 'instrument not connected'}
    power.status = 500
    result = lager('supply', 'supply1', 'state', '--box', 'bench-a', '--json')
    assert result.exit_code == exit_codes.FAILURE
    assert 'instrument not connected' in json.loads(result.stderr)['error']['problem']


def test_battery_state_json(lager, power):
    body = _json(lager('battery', 'battery1', 'state', '--box', 'bench-a', '--json'))
    assert body['action'] == 'print_state'
    assert body['state'] == STATE


# ---------------------------------------------------------------------------
# defaults
# ---------------------------------------------------------------------------

def test_defaults_json(lager, fake_box, monkeypatch):
    lager('defaults', 'add', '--supply-net', 'supply1')
    monkeypatch.setenv('LAGER_BOX', 'bench-b')
    for argv in (['defaults', '--json'], ['defaults', 'list', '--json']):
        body = _json(lager(*argv))
        assert body['defaults']['supply-net'] == 'supply1'
        assert body['env_box'] == 'bench-b'


def test_defaults_json_with_none_set(lager, fake_box):
    assert _json(lager('defaults', '--json')) == {'defaults': {}, 'env_box': None}


# ---------------------------------------------------------------------------
# debug
# ---------------------------------------------------------------------------

debug_mod = importlib.import_module('cli.commands.development.debug.commands')
DEBUG_NET = {'name': 'dbg', 'role': 'debug', 'channel': 'NRF52840_XXAA'}


class _Obj:
    net_name = 'dbg'


class _Client:
    def __init__(self):
        self.calls = []

    def get_info(self, net, probe=False):
        return {'net_name': 'dbg', 'device': 'NRF52840_XXAA', 'arch': 'arm',
                'probe': 'jlink', 'gdbserver_running': False, 'target_attached': None}

    def __getattr__(self, name):
        def record(*a, **k):
            self.calls.append(name)
            return {}
        return record

    def close(self):
        pass


def _debug(command, args, client, env=None, input=None):
    with patch.object(debug_mod, '_resolve_box_with_username',
                      lambda ctx, box: ('192.0.2.10', 'lagerdata')), \
         patch.object(debug_mod, '_get_debug_net', lambda ctx, box, net_name=None: DEBUG_NET), \
         patch.object(debug_mod, '_resolve_debug_scripts', lambda ctx, name, net: (None, None)), \
         patch.object(debug_mod, '_get_service_client', lambda box: client):
        return CliRunner().invoke(command, args, obj=_Obj(), env=env, input=input,
                                  catch_exceptions=False)


def test_debug_status_json():
    body = _json(_debug(debug_mod.status, ['--box', 'bench-a', '--json'], _Client()))
    assert body == {'net': 'dbg', 'device': 'NRF52840_XXAA', 'arch': 'arm',
                    'probe': 'jlink', 'gdbserver_running': False,
                    'target_attached': None, 'last_image': None}


def test_global_json_mode_never_approves_an_erase():
    client = _Client()
    result = _debug(debug_mod.erase, ['--box', 'bench-a'], client,
                    env={'LAGER_OUTPUT': 'json'})
    assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
    assert 'erase' not in client.calls
    # Nothing on stdout: not the warning, not a prompt.
    assert result.stdout == ''
    assert json.loads(result.stderr)['error']['code'] == 'confirmation_required'


def test_a_local_json_flag_never_approves_an_erase():
    """--json selects the output format. It used to skip the confirmation too,
    so an agent that asked for JSON erased the chip without asking."""
    client = _Client()
    result = _debug(debug_mod.erase, ['--box', 'bench-a', '--json'], client,
                    env={'LAGER_NONINTERACTIVE': '1'})
    assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
    assert 'erase' not in client.calls
    assert result.stdout == ''
    assert 'Confirmation required' in result.stderr


def test_quiet_never_approves_an_erase():
    """--quiet drops the warning lines. It used to skip the confirmation too."""
    client = _Client()
    result = _debug(debug_mod.erase, ['--box', 'bench-a', '--quiet'], client,
                    env={'LAGER_NONINTERACTIVE': '1'})
    assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED
    assert 'erase' not in client.calls


def test_quiet_at_a_terminal_asks_without_the_warning(monkeypatch):
    from cli import output as output_mod
    monkeypatch.setattr(output_mod, 'stdin_is_tty', lambda: True)
    client = _Client()
    result = _debug(debug_mod.erase, ['--box', 'bench-a', '--quiet'], client, input='n\n')
    assert result.exit_code == exit_codes.DECLINED
    assert 'erase' not in client.calls
    assert 'Erase flash on NRF52840_XXAA? This cannot be undone.' in result.output
    assert 'WARNING' not in result.output


def test_json_with_yes_erases_and_prints_one_object():
    client = _Client()
    result = _debug(debug_mod.erase, ['--box', 'bench-a', '--json', '--yes'], client)
    assert result.exit_code == 0, result.output
    assert 'erase' in client.calls
    assert isinstance(json.loads(result.stdout), dict)


def test_json_at_a_terminal_still_asks_and_keeps_stdout_for_json(monkeypatch):
    from cli import output as output_mod
    monkeypatch.setattr(output_mod, 'stdin_is_tty', lambda: True)
    client = _Client()
    result = _debug(debug_mod.erase, ['--box', 'bench-a', '--json'], client, input='n\n')
    assert result.exit_code == exit_codes.DECLINED
    assert 'erase' not in client.calls
    assert 'WARNING: This will erase' in result.stderr
    assert 'Do you want to continue?' in result.stderr
    assert result.stdout == ''  # the question went to stderr too


# ---------------------------------------------------------------------------
# A missing net exits 3 with the envelope
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('argv', [
    ['debug', 'nosuch', 'erase'],
    ['debug', 'status'],
])
def test_a_missing_net_is_not_found(lager, fake_box, argv):
    fake_box.net('VDD', 'power-supply')
    result = lager('--output', 'json', *argv, '--box', 'bench-a')
    assert result.exit_code == exit_codes.NOT_FOUND, result.output
    assert result.stdout == ''
    assert json.loads(result.stderr)['error']['code'] == 'not_found'


def test_a_missing_net_names_the_ones_there_are(lager, fake_box):
    fake_box.net('dbg1', 'debug').net('dbg2', 'debug')
    result = lager('--output', 'json', 'debug', 'nosuch', 'erase', '--box', 'bench-a')
    assert result.exit_code == exit_codes.NOT_FOUND
    assert 'dbg1, dbg2' in json.loads(result.stderr)['error']['cause']


def test_an_unreachable_box_is_not_a_missing_net():
    from cli.core.net_helpers import missing_net_error
    err = missing_net_error('192.0.2.10', 'dbg', 'debug', [], reachable=False)
    assert err.exit_code == exit_codes.UNREACHABLE
