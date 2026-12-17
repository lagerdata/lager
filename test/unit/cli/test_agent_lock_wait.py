# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Agents queue for a box instead of failing with exit 6.

With ``LAGER_AGENT_ID`` set and no ``LAGER_LOCK_WAIT``, the default wait for
another holder's lock is 600 s, on both paths that meet a lock:

* ``acquire_box_lock`` (``lager python`` and the admin commands), which
  already waited; and
* ``_check_box_lock``, the pre-command check every non-read command runs,
  which used to exit 6 at once and now polls ``GET /lock`` until the box is
  free or this session's.

While waiting, JSON mode prints a ``{"progress": {"event": "lock_wait", ...}}``
line on stderr at once and every 10 s. Past the wait it still exits 6. With no
agent ID nothing changes: the pre-command check refuses at once.
"""

from __future__ import annotations

import json
import socket
from unittest import mock

import pytest
import requests

from cli import box_storage, exit_codes, output
from cli.context.ci_detection import CIEnvironment

HOST = socket.gethostname()
OTHER_AGENT = f'agent:other:alice@{HOST}'


class _Resp:
    headers: dict = {}

    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError('no body')
        return self._body


class _Clock:
    """``time.monotonic`` and ``time.sleep`` that advance together, instantly."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key in ('LAGER_AGENT_ID', 'LAGER_LOCK_HOLDER', 'LAGER_LOCK_WAIT', 'CI',
                'GITHUB_ACTIONS', 'GITHUB_RUN_ID'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('LAGER_USER', 'alice')
    monkeypatch.setattr(box_storage, '_agent_id_warned', False)
    monkeypatch.setattr(box_storage, '_lock_wait_warned', False)
    monkeypatch.setattr(box_storage, '_check_gateway', lambda resp, ip, **k: resp)
    monkeypatch.setattr(box_storage, '_gateway_kwargs', lambda ip: {})
    with mock.patch('cli.context.ci_detection.get_ci_environment',
                    return_value=CIEnvironment.HOST):
        yield


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr('time.monotonic', c.monotonic)
    monkeypatch.setattr('time.sleep', c.sleep)
    return c


def _progress_lines(err):
    lines = []
    for line in err.splitlines():
        line = line.strip()
        if not line:
            continue
        body = json.loads(line)  # every stderr line in JSON mode parses
        if 'progress' in body:
            lines.append(body['progress'])
    return lines


# ---------------------------------------------------------------------------
# The default wait
# ---------------------------------------------------------------------------

class TestDefaultWait:
    def test_dev_without_agent_is_zero(self):
        assert box_storage.default_lock_wait_seconds() == 0

    def test_agent_is_600(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        assert box_storage.default_lock_wait_seconds() == 600

    def test_env_wins_over_agent(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        monkeypatch.setenv('LAGER_LOCK_WAIT', '5')
        assert box_storage.default_lock_wait_seconds() == 5

    def test_ci_keeps_1800_with_agent(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        with mock.patch('cli.context.ci_detection.get_ci_environment',
                        return_value=CIEnvironment.GITHUB):
            assert box_storage.default_lock_wait_seconds() == 1800

    def test_invalid_agent_id_is_the_dev_default(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'not:valid')
        assert box_storage.default_lock_wait_seconds() == 0


# ---------------------------------------------------------------------------
# The pre-command check
# ---------------------------------------------------------------------------

class TestPreCommandCheck:
    def _gets(self, monkeypatch, replies):
        replies = iter(replies)
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return next(replies)

        monkeypatch.setattr(requests, 'get', fake_get)
        return calls

    def test_no_agent_refuses_at_once(self, monkeypatch, clock):
        calls = self._gets(monkeypatch, [_Resp(200, {'locked': True, 'user': 'bob'})])
        with pytest.raises(SystemExit) as exc:
            box_storage._check_box_lock('10.0.0.1', 'bench')
        assert exc.value.code == exit_codes.LOCKED
        assert len(calls) == 1
        assert clock.now == 1000.0

    def test_agent_waits_until_the_box_is_free(self, monkeypatch, clock):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        calls = self._gets(monkeypatch, [
            _Resp(200, {'locked': True, 'user': OTHER_AGENT}),
            _Resp(200, {'locked': True, 'user': OTHER_AGENT}),
            _Resp(200, {'locked': False}),
        ])
        box_storage._check_box_lock('10.0.0.1', 'bench')  # returns: may run
        assert len(calls) == 3

    def test_agent_stops_waiting_when_the_lock_becomes_its_own(self, monkeypatch, clock):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        self._gets(monkeypatch, [
            _Resp(200, {'locked': True, 'user': OTHER_AGENT}),
            _Resp(200, {'locked': True, 'user': f'agent:fw:alice@{HOST}'}),
        ])
        box_storage._check_box_lock('10.0.0.1', 'bench')

    def test_agent_waits_behind_a_plain_user_lock(self, monkeypatch, clock):
        # A person's `lager boxes lock` is not an agent's to use.
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        calls = self._gets(monkeypatch, [
            _Resp(200, {'locked': True, 'user': 'alice'}),
            _Resp(200, {'locked': False}),
        ])
        box_storage._check_box_lock('10.0.0.1', 'bench')
        assert len(calls) == 2

    def test_agent_exits_6_after_the_wait(self, monkeypatch, clock, capsys):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        monkeypatch.setenv('LAGER_LOCK_WAIT', '7')
        monkeypatch.setattr(requests, 'get', lambda url, **k: _Resp(
            200, {'locked': True, 'user': OTHER_AGENT}))
        with pytest.raises(SystemExit) as exc:
            box_storage._check_box_lock('10.0.0.1', 'bench')
        assert exc.value.code == exit_codes.LOCKED
        assert clock.now - 1000.0 == pytest.approx(7, abs=0.5)
        err = capsys.readouterr().err
        assert 'Gave up after waiting 7s.' in err
        assert 'agent other' in err

    def test_agent_json_progress_and_envelope(self, monkeypatch, clock, capsys):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        monkeypatch.setenv('LAGER_LOCK_WAIT', '25')
        output.set_mode('json')
        monkeypatch.setattr(requests, 'get', lambda url, **k: _Resp(
            200, {'locked': True, 'user': OTHER_AGENT}))
        with pytest.raises(SystemExit) as exc:
            box_storage._check_box_lock('10.0.0.1', 'bench')
        assert exc.value.code == exit_codes.LOCKED
        err = capsys.readouterr().err
        progress = _progress_lines(err)
        # At once, then every 10 s: 0, 10, 20.
        assert [p['waited_s'] for p in progress] == [0, 10, 20]
        assert all(p['event'] == 'lock_wait' and p['box'] == 'bench'
                   and p['timeout_s'] == 25 for p in progress)
        assert progress[0]['holder'] == f'agent other (alice@{HOST})'
        envelope = json.loads(err.strip().splitlines()[-1])['error']
        assert envelope['code'] == 'locked'

    def test_read_only_command_never_waits(self, monkeypatch, clock):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        calls = self._gets(monkeypatch, [_Resp(200, {'locked': True, 'user': OTHER_AGENT})])
        box_storage._check_box_lock('10.0.0.1', 'bench', read_only=True)
        assert len(calls) == 1
        assert clock.now == 1000.0

    def test_box_that_stops_answering_ends_the_wait(self, monkeypatch, clock):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        replies = iter([_Resp(200, {'locked': True, 'user': OTHER_AGENT})])

        def fake_get(url, **kwargs):
            try:
                return next(replies)
            except StopIteration:
                raise requests.exceptions.ConnectionError('gone') from None

        monkeypatch.setattr(requests, 'get', fake_get)
        box_storage._check_box_lock('10.0.0.1', 'bench')


# ---------------------------------------------------------------------------
# acquire_box_lock
# ---------------------------------------------------------------------------

class TestAcquire:
    def _setup(self, monkeypatch, posts):
        posts = iter(posts)
        monkeypatch.setattr(requests, 'get', lambda url, **k: _Resp(200, {'locked': False}))
        monkeypatch.setattr(requests, 'post', lambda url, **k: next(posts))

    def test_two_agents_do_not_share_the_lock(self, monkeypatch, clock):
        # Agent fw meets agent other's lock: it waits, it does not resume it.
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        holder = box_storage.get_lock_holder()
        self._setup(monkeypatch, [
            _Resp(409, {'lock': {'user': OTHER_AGENT}}),
            _Resp(200, {'locked': True, 'user': holder, 'previous_user': None}),
        ])
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'bench', holder,
            wait_seconds=box_storage.default_lock_wait_seconds(), quiet=False)
        assert state == 'acquired'

    def test_json_progress_replaces_the_text_line(self, monkeypatch, clock, capsys):
        output.set_mode('json')
        self._setup(monkeypatch, [_Resp(409, {'lock': {'user': 'bob'}})] * 30)
        with pytest.raises(SystemExit) as exc:
            box_storage.acquire_box_lock('10.0.0.1', 'bench', 'alice',
                                         wait_seconds=15, poll=2.0)
        assert exc.value.code == exit_codes.LOCKED
        err = capsys.readouterr().err
        assert 'waiting up to' not in err
        progress = _progress_lines(err)
        assert [p['waited_s'] for p in progress] == [0, 10]
        assert progress[0]['holder'] == 'bob'

    def test_text_mode_prints_one_line(self, monkeypatch, clock, capsys):
        self._setup(monkeypatch, [_Resp(409, {'lock': {'user': 'bob'}})] * 30)
        with pytest.raises(SystemExit):
            box_storage.acquire_box_lock('10.0.0.1', 'bench', 'alice',
                                         wait_seconds=15, poll=2.0)
        err = capsys.readouterr().err
        assert err.count("Box 'bench' is locked by bob; waiting up to 15s for release...") == 1
        assert 'progress' not in err
