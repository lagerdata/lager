# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""lager.testing.fixtures: resolving a saved net, and restoring it after a test.

The restore goes through the box's ``POST /bench/safe`` with a ``nets`` filter,
so a test's teardown puts back only the net it used. A net that declares no
``safe_state`` is never touched, and a restore that fails is raised as a
bench fault: the next test must not start from a bench in an unknown state.
"""

from unittest.mock import MagicMock

import pytest

from lager import is_bench_fault
from lager.nets.constants import NetType
from lager.nets.net import Net
from lager.testing import fixtures

SAVED = [
    {'name': 'vbat', 'role': 'power-supply', 'safe_state': 'off'},
    {'name': 'uart0', 'role': 'uart'},
]


@pytest.fixture
def nets(monkeypatch):
    got = []
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: SAVED))

    def fake_get(cls, name, type):
        got.append((name, type))
        return f'<net {name}>'
    monkeypatch.setattr(Net, 'get', classmethod(fake_get))
    return got


def _reply(status=200, body=None):
    resp = MagicMock(status_code=status)
    resp.json.return_value = body
    return resp


def test_resolve_uses_the_saved_role(nets):
    net, rec = fixtures.resolve_net('vbat')
    assert net == '<net vbat>' and rec['safe_state'] == 'off'
    assert nets == [('vbat', NetType.PowerSupply)]


def test_a_net_this_box_lacks_skips(nets):
    with pytest.raises(pytest.skip.Exception):
        fixtures.resolve_net('nope')


def test_the_wrong_role_is_an_error(nets):
    with pytest.raises(pytest.UsageError):
        fixtures.resolve_net('uart0', role='power-supply')


def test_restore_posts_only_that_net(monkeypatch):
    monkeypatch.setenv('LAGER_PROCESS_ID', 'job-7')
    post = MagicMock(return_value=_reply(body={'ok': True, 'nets': []}))
    fixtures.restore_net('vbat', post=post)
    assert post.call_args.args[0].endswith('/bench/safe')
    assert post.call_args.kwargs['json'] == {'reason': 'test-teardown', 'job': 'job-7', 'nets': ['vbat']}


@pytest.mark.parametrize('post', [
    MagicMock(side_effect=OSError('refused')),
    MagicMock(return_value=_reply(500, None)),
    MagicMock(return_value=_reply(body={'ok': False, 'nets': [{'name': 'vbat', 'ok': False, 'error': 'timeout'}]})),
])
def test_a_failed_restore_is_a_bench_fault(post):
    with pytest.raises(Exception) as info:
        fixtures.restore_net('vbat', post=post)
    assert is_bench_fault(info.value)


def test_provide_restores_only_a_net_that_declares_a_safe_state(nets, monkeypatch):
    restored = []
    monkeypatch.setattr(fixtures, 'restore_net', restored.append)
    for name in ('vbat', 'uart0'):
        gen = fixtures._provide(name)
        assert next(gen) == f'<net {name}>'
        with pytest.raises(StopIteration):
            next(gen)
    assert restored == ['vbat']
