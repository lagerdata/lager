# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager bench safe` and `lager nets set-safe-state`.

`bench safe` shows what it will do, asks first, applies every net's safe state
through POST /bench/safe, and exits 1 when any net could not be restored. A box
that predates the route gets an update prompt. `nets set-safe-state` records the
value; the box validates it against the net's role.
"""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from cli.commands.box.bench import box_bench
from cli.commands.box.nets import nets as nets_group


class _Response:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ''

    def json(self):
        if self._payload is None:
            raise ValueError('no json')
        return self._payload


PLAN = {'nets': [{'name': 'VDD', 'role': 'power-supply', 'target': 'off'},
                 {'name': 'RESET', 'role': 'gpio', 'target': 'low'}]}


def _report(ok=True):
    return {'ok': ok, 'reason': 'cli', 'job': None, 'startedAt': '2026-12-17T10:00:00.000000Z',
            'durationS': 0.4, 'skipped': None, 'error': None,
            'nets': [{'name': 'VDD', 'role': 'power-supply', 'target': 'off', 'ok': True,
                      'error': None},
                     {'name': 'RESET', 'role': 'gpio', 'target': 'low', 'ok': ok,
                      'error': None if ok else 'LabJack did not answer'}]}


class Box:
    def __init__(self, plan=PLAN, report=None, status=200):
        self.plan = plan
        self.report = report or _report()
        self.status = status
        self.calls = []

    def request(self, method, url, json=None, timeout=None, headers=None):
        self.calls.append((method, url, json))
        if self.status != 200:
            return _Response(self.status, {'error': 'not found'})
        return _Response(200, self.plan if method == 'GET' else self.report)


def _invoke(box, *args, input=None):
    with patch('cli.commands.box.bench.requests.request', box.request), \
         patch('cli.commands.box.bench.auth_headers_for_box', return_value={}), \
         patch('cli.commands.box.bench._check_gateway', side_effect=lambda resp, ip: resp), \
         patch('cli.core.net_helpers.resolve_box_locked', return_value='10.0.0.5'):
        return CliRunner().invoke(box_bench, ['safe', '--box', 'bx', *args], input=input)


def _posts(box):
    return [c for c in box.calls if c[0] == 'POST']


def test_yes_applies_and_reports_pass():
    box = Box()
    result = _invoke(box, '--yes')
    assert result.exit_code == 0, result.output
    assert _posts(box) == [('POST', 'http://10.0.0.5:9000/bench/safe', {'reason': 'cli'})]
    assert 'PASS  VDD' in result.output and 'PASS  RESET' in result.output
    assert 'All 2 net(s)' in result.output


def test_the_plan_is_shown_and_a_no_applies_nothing():
    box = Box()
    result = _invoke(box, input='n\n')
    assert result.exit_code == 7  # DECLINED
    assert 'VDD  (power-supply)  -> off' in result.output
    assert _posts(box) == []


def test_a_yes_at_the_prompt_applies():
    box = Box()
    result = _invoke(box, input='y\n')
    assert result.exit_code == 0, result.output
    assert len(_posts(box)) == 1


def test_a_failed_net_exits_1_and_names_it():
    box = Box(report=_report(ok=False))
    result = _invoke(box, '--yes')
    assert result.exit_code == 1
    assert 'FAIL  RESET' in result.output
    assert 'LabJack did not answer' in result.output


def test_json_is_the_report():
    box = Box()
    result = _invoke(box, '--yes', '--json')
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == _report()


def test_json_without_yes_needs_confirmation_and_applies_nothing():
    box = Box()
    result = _invoke(box, '--json')
    assert result.exit_code == 8  # CONFIRMATION_REQUIRED
    assert _posts(box) == []


def test_nothing_declared_exits_0_without_asking():
    box = Box(plan={'nets': []})
    result = _invoke(box)
    assert result.exit_code == 0, result.output
    assert 'nothing to restore' in result.output
    assert _posts(box) == []


def test_an_old_box_gets_an_update_prompt():
    box = Box(status=404)
    result = _invoke(box, '--yes')
    assert result.exit_code == 9  # NOT_SUPPORTED
    assert 'lager update --box 10.0.0.5' in result.output


# --------------------------------------------------------------------------- #
# lager nets set-safe-state                                                   #
# --------------------------------------------------------------------------- #

class NetsBox:
    def __init__(self, status=200, error=None):
        self.calls = []
        self.status = status
        self.error = error

    def request(self, method, url, json=None, params=None, headers=None, timeout=None):
        self.calls.append((method, url, json))
        if self.status != 200:
            return _Response(self.status, {'error': self.error})
        return _Response(200, {'ok': True, 'safe_state': (json or {}).get('safe_state')})


@pytest.fixture
def nets_box():
    fake = NetsBox()
    with patch('requests.request', fake.request), \
         patch('cli.box_storage._check_box_lock', lambda *a, **k: None), \
         patch('cli.box_storage.get_box_ip', lambda name: None):
        yield fake


def _nets(*args):
    return CliRunner().invoke(nets_group, [*args, '--box', '10.0.0.9'], obj=None)


def test_sets_several_nets(nets_box):
    result = _nets('set-safe-state', 'VDD', 'VBAT', 'off')
    assert result.exit_code == 0, result.output
    assert [(m, u.split(':9000')[1], b) for m, u, b in nets_box.calls] == [
        ('PUT', '/nets/VDD/safe-state', {'safe_state': 'off'}),
        ('PUT', '/nets/VBAT/safe-state', {'safe_state': 'off'}),
    ]


def test_none_clears(nets_box):
    result = _nets('set-safe-state', 'VDD', 'none')
    assert result.exit_code == 0
    assert nets_box.calls[0][2] == {'safe_state': None}
    assert 'never touched' in result.output


def test_role_is_passed_through(nets_box):
    result = _nets('set-safe-state', 'K', 'off', '--role', 'battery')
    assert result.exit_code == 0
    assert nets_box.calls[0][2] == {'safe_state': 'off', 'role': 'battery'}


def test_an_unknown_state_is_a_usage_error(nets_box):
    result = _nets('set-safe-state', 'VDD', 'unplugged')
    assert result.exit_code == 2
    assert nets_box.calls == []


def test_the_state_is_required(nets_box):
    assert _nets('set-safe-state', 'VDD').exit_code == 2


def test_the_boxs_refusal_is_shown():
    fake = NetsBox(status=400, error="net 'PORT1': USB hub ports are never changed")
    with patch('requests.request', fake.request), \
         patch('cli.box_storage._check_box_lock', lambda *a, **k: None), \
         patch('cli.box_storage.get_box_ip', lambda name: None):
        result = _nets('set-safe-state', 'PORT1', 'off')
    assert result.exit_code == 1
    assert 'USB hub ports are never changed' in result.output
