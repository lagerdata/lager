# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The client side of the bench policy.

* A box's ``policy_denied`` answer ends any command with exit 11, in text and
  JSON mode, whichever code path received it -- including through a command's
  own ``except Exception``.
* Nothing else changes: other 403s and every other answer pass untouched.
* ``lager hello --json`` reports the policy.
* ``lager policy set`` refuses without a terminal (exit 8): a human signs.
* The CLI's copy of the document rules agrees with the box's.
"""

import datetime as dt
import importlib.util
import json
import os

import pytest
import requests
from click.testing import CliRunner

from cli import exit_codes
from cli.agent import policy as policy_doc

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
REFUSAL = {'error': "Refused set on net 'VDD': the bench policy allows enable on this net.",
           'reason': 'policy_denied', 'rule': 'not_in_envelope', 'net': 'VDD',
           'action': 'set', 'mode': 'envelope', 'policy_hash': 'sha256:abc',
           'bound': ['enable']}


def _response(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers['Content-Type'] = 'application/json'
    return response


@pytest.fixture
def transport(monkeypatch):
    """Answer every HTTP request at the transport, below Session.send."""
    routes = {}

    def send(adapter, request, **kwargs):
        for suffix, (status, body) in routes.items():
            if request.url.split('?')[0].endswith(suffix):
                response = _response(status, body)
                response.request = request
                response.url = request.url
                return response
        response = _response(200, {})
        response.request = request
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    return routes


# ---------------------------------------------------------------------------
# map_policy_refusals
# ---------------------------------------------------------------------------

def test_a_refusal_becomes_exit_11(transport):
    from cli.errors import LagerError
    transport['/x'] = (403, REFUSAL)
    with pytest.raises(LagerError) as caught:
        with policy_doc.map_policy_refusals():
            requests.get('http://box:9000/x')
    error = caught.value
    assert error.exit_code == exit_codes.POLICY_DENIED == 11
    assert 'not_in_envelope' in error.cause and 'VDD' in error.cause
    assert error.fixes == [policy_doc.FIX]


def test_a_broad_except_in_a_command_cannot_swallow_it(transport):
    from cli.errors import LagerError
    transport['/x'] = (403, REFUSAL)
    with pytest.raises(LagerError) as caught:
        with policy_doc.map_policy_refusals():
            try:
                requests.Session().post('http://box:9000/x', json={})
            except Exception:  # noqa: BLE001 -- the pattern being guarded against
                pytest.fail('the refusal was caught as an ordinary exception')
    assert caught.value.exit_code == 11


@pytest.mark.parametrize('status, body', [
    (403, {'error': 'nope', 'reason': 'net_in_use'}),
    (403, {'error': 'forbidden'}),
    (200, {'reason': 'policy_denied'}),
    (500, REFUSAL),
])
def test_other_answers_pass_untouched(transport, status, body):
    transport['/x'] = (status, body)
    with policy_doc.map_policy_refusals():
        response = requests.get('http://box:9000/x')
    assert response.status_code == status


def test_the_hook_is_removed_afterwards(transport):
    original = requests.Session.send
    with policy_doc.map_policy_refusals():
        assert requests.Session.send is not original
    assert requests.Session.send is original


# ---------------------------------------------------------------------------
# Through the real command tree
# ---------------------------------------------------------------------------

@pytest.fixture
def live_http(fake_box, monkeypatch, transport):
    """Undo fake_box's requests.get so calls reach Session.send.

    `hello` resolves its box itself, so save `bench-a` for real.
    """
    import os
    with open(os.path.join(os.environ['LAGER_CONFIG_FILE_DIR'], '.lager'), 'w') as handle:
        json.dump({'BOXES': {'bench-a': {'ip': fake_box.IP, 'user': 'benchuser'}}}, handle)
    monkeypatch.setattr('requests.get', requests.api.get)
    monkeypatch.setattr('requests.post', requests.api.post)
    return transport


def _run(*argv):
    from cli.main import cli
    return CliRunner().invoke(cli, list(argv), catch_exceptions=False)


def test_a_command_refused_by_the_box_exits_11_with_the_envelope(live_http):
    live_http['/status'] = (403, REFUSAL)
    result = _run('--output', 'json', 'hello', '--box', 'bench-a')
    assert result.exit_code == 11, result.output
    envelope = json.loads(result.stderr.strip().splitlines()[-1])['error']
    assert envelope['code'] == 'policy_denied'
    assert envelope['exit_code'] == 11


def test_text_mode_names_the_rule(live_http):
    live_http['/status'] = (403, REFUSAL)
    result = _run('hello', '--box', 'bench-a')
    assert result.exit_code == 11
    assert 'not_in_envelope' in result.output


def test_hello_json_reports_the_policy(live_http):
    summary = {'state': 'active', 'mode': 'envelope', 'hash': 'sha256:abc', 'serial': 2,
               'expires_at': '2026-12-18T00:00:00Z'}
    live_http['/status'] = (200, {'version': '0.72.0', 'policy': summary})
    live_http['/hello'] = (200, {})
    result = _run('hello', '--box', 'bench-a', '--json')
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)['policy'] == summary


def test_hello_text_shows_a_policy_only_when_one_is_set(live_http):
    live_http['/status'] = (200, {'version': '0.72.0', 'policy': {'state': 'none'}})
    live_http['/hello'] = (200, {})
    assert 'Policy' not in _run('hello', '--box', 'bench-a').output
    live_http['/status'] = (200, {'version': '0.72.0', 'policy': {
        'state': 'active', 'mode': 'envelope', 'expires_at': '2026-12-18T00:00:00Z'}})
    assert 'Policy: envelope until 2026-12-18T00:00:00Z' in _run('hello', '--box', 'bench-a').output


@pytest.mark.parametrize('argv', [
    ['policy', 'set', '--mode', 'autonomous', '--box', 'bench-a'],
    ['policy', 'init', '--box', 'bench-a'],
    ['policy', 'clear', '--box', 'bench-a'],
])
def test_signing_needs_a_terminal(fake_box, argv):
    result = _run('--output', 'json', *argv)
    assert result.exit_code == exit_codes.CONFIRMATION_REQUIRED, result.output
    assert 'terminal' in json.loads(result.stderr.strip().splitlines()[-1])['error']['problem']


def test_policy_show_on_a_box_without_the_endpoint(live_http):
    live_http['/policy'] = (404, {})
    result = _run('--output', 'json', 'policy', 'show', '--box', 'bench-a')
    assert result.exit_code == exit_codes.NOT_SUPPORTED


def test_policy_show_json(live_http):
    view = {'state': 'active', 'mode': 'autonomous', 'document': None}
    live_http['/policy'] = (200, view)
    result = _run('policy', 'show', '--box', 'bench-a', '--json')
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == view


def test_policy_validate(tmp_path, fake_box):
    good = tmp_path / 'good.json'
    good.write_text(json.dumps({'mode': 'envelope', 'nets': {'SWD': ['flash']},
                                'python': {'allowed': True, 'max_job_seconds': 600}}))
    result = _run('policy', 'validate', str(good), '--json')
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)['mode'] == 'envelope'

    bad = tmp_path / 'bad.yaml'
    bad.write_text('mode: envelope\nnets:\n  SWD: [explode]\n')
    result = _run('--output', 'json', 'policy', 'validate', str(bad))
    assert result.exit_code == exit_codes.USAGE
    assert 'explode' in result.stderr


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------

def _box_policy():
    spec = importlib.util.spec_from_file_location(
        'box_policy_for_parity', os.path.join(REPO, 'box', 'lager', 'policy.py'))
    module = importlib.util.module_from_spec(spec)
    # @dataclass looks its module up in sys.modules while the class is built.
    import sys
    sys.modules.setdefault('box_policy_for_parity', module)
    spec.loader.exec_module(module)
    return sys.modules['box_policy_for_parity']


NOW = '2026-12-17T12:00:00Z'
BASE = {'schema': 'lager.policy/1', 'mode': 'envelope', 'serial': 1, 'issued_at': NOW,
        'expires_at': '2026-12-17T20:00:00Z', 'nets': {'SWD': ['flash']}, 'protected': [],
        'python': {'allowed': True}, 'net_bindings': {}}


@pytest.mark.parametrize('change', [
    {},
    {'mode': 'supervised', 'expires_at': None},
    {'mode': 'autonomous'},
    {'schema': 'x'},
    {'mode': 'other'},
    {'serial': -1},
    {'expires_at': None},
    {'expires_at': '2026-12-25T12:00:01Z'},
    {'expires_at': '2026-12-17T11:00:00Z'},
    {'issued_at': '2026-12-17 12:00'},
    {'nets': {'SWD': ['fly']}},
    {'nets': {'SWD': 'flash'}},
    {'protected': ['']},
    {'python': {'allowed': 1}},
    {'python': {'max_job_seconds': 0}},
    {'net_bindings': {'VDD': {'safety_limits': 3}}},
    {'source': 7},
])
def test_the_cli_and_box_rules_agree(change):
    box = _box_policy()
    doc = dict(BASE, **change)
    doc = {k: v for k, v in doc.items() if v is not None}
    try:
        box.validate_document(doc)
        box_ok = True
    except box.PolicyError:
        box_ok = False
    try:
        policy_doc.validate_document(doc)
        cli_ok = True
    except policy_doc.PolicyDocumentError:
        cli_ok = False
    assert box_ok == cli_ok, change


def test_the_cli_knows_the_box_vocabulary():
    box = _box_policy()
    assert policy_doc.ACTIONS == box.ACTIONS
    assert set(policy_doc.MODES) == set(box.MODES)
    assert policy_doc.SCHEMA == box.SCHEMA
    assert policy_doc.NAMESPACE == box.NAMESPACE
    assert policy_doc._MEASUREMENT_ROLES == box.MEASUREMENT_ROLES


def test_bindings_cover_every_saved_net():
    saved = [
        {'name': 'VDD', 'role': 'power-supply', 'address': 'A', 'channel': 1,
         'safety_limits': {'max_voltage': 3.6}},
        {'name': 'SCOPE', 'role': 'scope', 'address': 'S'},
        {'name': 'K', 'role': 'scope', 'address': 'K'},
        {'name': 'K', 'role': 'battery', 'address': 'K'},
        {'name': 'G', 'role': 'gpio', 'pin': 4},
        'junk',
    ]
    bindings = policy_doc.build_bindings(saved)
    assert set(bindings) == {'VDD', 'SCOPE', 'K', 'G'}
    assert bindings['VDD'] == {'role': 'power-supply', 'address': 'A', 'channel': 1,
                               'safety_limits': {'max_voltage': 3.6}}
    assert bindings['K']['role'] == 'battery'      # the gated role wins
    assert bindings['G']['channel'] == 4


def test_complete_document_defaults():
    from cli.commands.box import policy as cmd
    now = dt.datetime(2026, 12, 17, 12, tzinfo=dt.timezone.utc)
    doc = cmd.complete_document({'mode': 'envelope'}, box_name='b', serial=3, issuer='SHA256:x',
                                saved_nets=[], now=now)
    assert doc['expires_at'] == '2026-12-17T20:00:00Z'
    assert doc['issued_at'] == '2026-12-17T12:00:00Z'
    assert doc['source'] == 'local' and doc['serial'] == 3
    policy_doc.validate_document(doc)
    supervised = cmd.complete_document({'mode': 'supervised'}, box_name='b', serial=1,
                                       issuer='', saved_nets=[], now=now)
    assert 'expires_at' not in supervised
    longer = cmd.complete_document({'mode': 'autonomous'}, box_name='b', serial=1, issuer='',
                                   saved_nets=[], now=now, expires=cmd.parse_duration('2d'))
    assert longer['expires_at'] == '2026-12-19T12:00:00Z'


def test_options_build_the_draft():
    from cli.commands.box import policy as cmd
    draft = cmd._draft_from_options({}, 'envelope', ('SWD=flash,reset', 'VDD=set'),
                                    ('HUB3',), True, 600)
    assert draft == {'mode': 'envelope', 'nets': {'SWD': ['flash', 'reset'], 'VDD': ['set']},
                     'protected': ['HUB3'], 'python': {'allowed': True, 'max_job_seconds': 600}}


def test_unknown_nets_allows_reserved_names():
    doc = {'nets': {'dfu': ['flash'], 'VDD': ['set'], 'GHOST': ['set']}, 'protected': ['HUB3']}
    assert policy_doc.unknown_nets(doc, ['VDD']) == ['GHOST', 'HUB3']


def test_a_key_without_a_passphrase_is_refused(tmp_path):
    import shutil
    import subprocess
    if shutil.which('ssh-keygen') is None:
        pytest.skip('needs ssh-keygen')
    from cli.commands.box import policy as cmd
    from cli.errors import LagerError
    key = tmp_path / 'k'
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
    with pytest.raises(LagerError, match='no passphrase'):
        cmd._check_key(str(key))
    locked = tmp_path / 'locked'
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', 'correct horse', '-f',
                    str(locked)], check=True)
    assert cmd._check_key(str(locked)) == str(locked)


def test_the_uart_client_exits_11_on_a_policy_refusal():
    from cli.commands.communication.websocket_client import UARTWebSocketClient
    client = UARTWebSocketClient.__new__(UARTWebSocketClient)
    client.capture = True
    client.policy_denied = None
    client.failure = None
    client.netname = 'uart1'
    client.box_label = None
    import threading
    client.stop_event = threading.Event()
    client._on_error({'message': 'Refused send', **REFUSAL})
    assert client.bounded_exit_code() == exit_codes.POLICY_DENIED


def test_exit_code_11_is_named():
    assert exit_codes.name_for(11) == 'policy_denied'
