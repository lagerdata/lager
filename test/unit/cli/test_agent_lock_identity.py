# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Per-agent lock identity: ``LAGER_AGENT_ID``.

Two agent sessions under one login on one machine used to resolve to the same
lock holder (the user name), so each read the other's lock as its own
(``already_ours``) and could drive the bench in the middle of the other's run.
With an agent ID each session holds the box under its own holder:

* ``get_lock_holder()`` is ``agent:<id>:<user>@<host>`` on a dev machine, and
  the CI holder with ``agent:<id>/`` in front under CI.
* An agent's holder matches only itself: never another agent, never a plain
  user lock, never an email holder.
* A person with no agent ID still treats a lock taken by one of their own
  agents on this machine as theirs, so nothing changes for a person.
* With no agent ID set, every rule is what it was.
"""

from __future__ import annotations

import socket
from unittest import mock

import pytest
from click.testing import CliRunner

from cli import box_storage
from cli.box_storage import (
    format_lock_user,
    get_agent_id,
    get_lock_holder,
    holder_is_ours,
    is_agent_holder,
)
from cli.context.ci_detection import CIEnvironment

HOST = socket.gethostname()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ('LAGER_AGENT_ID', 'LAGER_LOCK_HOLDER', 'LAGER_USER', 'LAGER_LOCK_WAIT',
                'CI', 'GITHUB_ACTIONS', 'GITHUB_RUN_ID', 'DRONE', 'GITLAB_CI',
                'BITBUCKET_BUILD_NUMBER', 'JENKINS_URL', 'BUILD_TAG'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('LAGER_USER', 'alice')
    monkeypatch.setattr(box_storage, '_agent_id_warned', False)
    with mock.patch('cli.context.ci_detection.get_ci_environment',
                    return_value=CIEnvironment.HOST):
        yield


# ---------------------------------------------------------------------------
# The agent ID and the holder built from it
# ---------------------------------------------------------------------------

class TestAgentId:
    def test_unset_is_none(self):
        assert get_agent_id() is None

    @pytest.mark.parametrize('value', ['fw', 'test-2', 'claude.session_7', 'a' * 64])
    def test_accepted(self, monkeypatch, value):
        monkeypatch.setenv('LAGER_AGENT_ID', value)
        assert get_agent_id() == value

    @pytest.mark.parametrize('value', ['a:b', 'me@host', 'has space', 'a' * 65, 'x/y'])
    def test_rejected_warns_once_and_is_ignored(self, monkeypatch, capsys, value):
        monkeypatch.setenv('LAGER_AGENT_ID', value)
        assert get_agent_id() is None
        assert get_agent_id() is None
        err = capsys.readouterr().err
        assert err.count('LAGER_AGENT_ID') == 1
        # Ignored means the holder is the plain one, as with no ID.
        assert get_lock_holder() == 'alice'


class TestHolder:
    def test_no_agent_id_is_unchanged(self):
        assert get_lock_holder() == 'alice'

    def test_dev_agent_holder(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        assert get_lock_holder() == f'agent:fw:alice@{HOST}'

    def test_dev_agent_holder_has_no_pid(self, monkeypatch):
        # One identity for the whole session, so its second command still
        # recognizes the lock its first command took.
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        with mock.patch('os.getpid', return_value=111):
            first = get_lock_holder()
        with mock.patch('os.getpid', return_value=222):
            assert get_lock_holder() == first

    def test_explicit_holder_still_wins(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        monkeypatch.setenv('LAGER_LOCK_HOLDER', 'pinned')
        assert get_lock_holder() == 'pinned'

    def test_ci_agent_holder_prefixes_the_ci_holder(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
        monkeypatch.setenv('GITHUB_RUN_ID', '9')
        monkeypatch.setenv('GITHUB_JOB', 'hil')
        monkeypatch.setenv('RUNNER_NAME', 'r1')
        with mock.patch('cli.context.ci_detection.get_ci_environment',
                        return_value=CIEnvironment.GITHUB), \
                mock.patch('os.getpid', return_value=42):
            holder = get_lock_holder()
        assert holder == 'agent:fw/ci:github:org/repo#9-1/hil@r1:42'
        assert is_agent_holder(holder)

    def test_ci_agent_holder_keeps_its_ci_scope(self, monkeypatch):
        # Two processes of one CI job with one agent ID are the same holder.
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
        monkeypatch.setenv('GITHUB_RUN_ID', '9')
        monkeypatch.setenv('GITHUB_JOB', 'hil')
        monkeypatch.setenv('RUNNER_NAME', 'r1')
        with mock.patch('cli.context.ci_detection.get_ci_environment',
                        return_value=CIEnvironment.GITHUB):
            with mock.patch('os.getpid', return_value=42):
                first = get_lock_holder()
            with mock.patch('os.getpid', return_value=43):
                second = get_lock_holder()
        assert holder_is_ours(first, second, 'alice')


# ---------------------------------------------------------------------------
# Who may use whose lock
# ---------------------------------------------------------------------------

AGENT_A = f'agent:a:alice@{HOST}'
AGENT_B = f'agent:b:alice@{HOST}'


class TestMatching:
    def test_agent_matches_itself(self):
        assert holder_is_ours(AGENT_A, AGENT_A, 'alice')

    def test_two_agents_on_one_login_do_not_match(self):
        assert not holder_is_ours(AGENT_A, AGENT_B, 'alice')
        assert not holder_is_ours(AGENT_B, AGENT_A, 'alice')

    def test_agent_does_not_take_a_plain_user_lock(self):
        # `lager boxes lock` by the person, or by the test harness, stores the
        # plain name. An agent queues behind it instead of sharing it.
        assert not holder_is_ours('alice', AGENT_A, 'alice')

    def test_agent_does_not_match_an_email_holder(self):
        assert not holder_is_ours('dash:1:Alice:alice@example.com', AGENT_A,
                                  'alice@example.com')

    def test_person_treats_own_agents_lock_as_theirs(self):
        assert holder_is_ours(AGENT_A, 'alice', 'alice')

    def test_person_does_not_take_another_users_agent_lock(self):
        assert not holder_is_ours(f'agent:a:bob@{HOST}', 'alice', 'alice')

    def test_person_does_not_take_own_agent_lock_from_another_host(self):
        assert not holder_is_ours('agent:a:alice@other-machine', 'alice', 'alice')

    def test_person_does_not_take_a_ci_agent_lock(self):
        assert not holder_is_ours('agent:a/ci:generic:h:1', 'alice', 'alice')

    @pytest.mark.parametrize('stored, holder, user, expected', [
        ('alice', 'alice', 'alice', True),
        ('bob', 'alice', 'alice', False),
        ('dash:1:Alice:alice@example.com', 'alice@example.com', 'alice@example.com', True),
        ('ci:generic:h:1', 'ci:generic:h:2', 'alice', True),
    ])
    def test_no_agent_rules_are_unchanged(self, stored, holder, user, expected):
        assert holder_is_ours(stored, holder, user) is expected

    def test_lock_held_by_self_uses_the_agent_rule(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'b')
        assert not box_storage._lock_held_by_self(AGENT_A)
        assert box_storage._lock_held_by_self(AGENT_B)
        monkeypatch.delenv('LAGER_AGENT_ID')
        assert box_storage._lock_held_by_self(AGENT_A)


# ---------------------------------------------------------------------------
# What a person sees in "locked by ..."
# ---------------------------------------------------------------------------

class TestFormat:
    def test_dev_agent(self):
        assert format_lock_user('agent:fw:alice@mac') == 'agent fw (alice@mac)'

    def test_ci_agent(self):
        assert format_lock_user('agent:fw/ci:generic:runner1:42') == 'agent fw (ci on runner1)'

    def test_malformed_agent_holder_is_shown_raw(self):
        assert format_lock_user('agent:') == 'agent:'

    def test_other_formats_unchanged(self):
        assert format_lock_user('dash:1:alice@example.com') == 'alice@example.com'
        assert format_lock_user('alice') == 'alice'


# ---------------------------------------------------------------------------
# `lager boxes lock` under an agent ID
# ---------------------------------------------------------------------------

class _Resp:
    status_code = 200
    headers = {}

    def json(self):
        return {'locked': True}


class TestBoxesLock:
    def _run(self, monkeypatch, *args):
        from cli.commands.box import lock as lock_mod
        sent = {}

        def fake_post(url, **kwargs):
            sent.update(kwargs.get('json') or {})
            return _Resp()

        monkeypatch.setattr(lock_mod, 'resolve_and_validate_box_with_name',
                            lambda ctx, box, **k: ('10.0.0.1', 'bench'))
        monkeypatch.setattr(lock_mod.requests, 'post', fake_post)
        monkeypatch.setattr('cli.box_storage._check_gateway', lambda resp, ip, **k: resp)
        result = CliRunner().invoke(lock_mod.lock, ['--box', 'bench', *args])
        return result, sent

    def test_person_locks_as_plain_user(self, monkeypatch):
        result, sent = self._run(monkeypatch)
        assert result.exit_code == 0, result.output
        assert sent['user'] == 'alice'

    def test_agent_locks_as_its_holder(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        result, sent = self._run(monkeypatch)
        assert result.exit_code == 0, result.output
        assert sent['user'] == f'agent:fw:alice@{HOST}'

    def test_explicit_user_still_wins(self, monkeypatch):
        monkeypatch.setenv('LAGER_AGENT_ID', 'fw')
        result, sent = self._run(monkeypatch, '--user', 'carol')
        assert result.exit_code == 0, result.output
        assert sent['user'] == 'carol'
