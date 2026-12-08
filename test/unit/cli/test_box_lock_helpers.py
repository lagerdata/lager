# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for cli/box_storage.py lock helpers added by the auto-lock work.

Covers:
- get_lock_holder(): dev fallback, LAGER_LOCK_HOLDER override, CI providers,
  matrix-safe uniqueness (pid + runner/host).
- acquire_box_lock(): acquired/already_ours states, 409 fail-fast,
  409 wait-then-retry, unreachable host returns ('unreachable', None).
- release_box_lock(): success / 403 / connection error never raises.
- heartbeat_box_lock(): 200 -> True, 404 -> False, transport error -> False.
- format_lock_user(): new ci:* formatting paths.
- default_lock_wait_seconds() CI vs dev defaults + env override.
- LockSession.dissolve(): the affordance `lager uninstall` uses once it has
  deleted the container serving the lock API.
"""

from __future__ import annotations

import os
from unittest import mock

import pytest
import requests

from cli import box_storage
from cli.context.ci_detection import CIEnvironment


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status_code, json_body=None, text=''):
        self.status_code = status_code
        self._json = json_body
        self.text = text

    def json(self):
        if self._json is None:
            raise ValueError('no body')
        return self._json


@pytest.fixture(autouse=True)
def _clear_lock_env(monkeypatch):
    for key in (
        'LAGER_LOCK_HOLDER', 'LAGER_USER', 'LAGER_LOCK_WAIT',
        'LAGER_LOCK_TTL', 'LAGER_LOCK_HEARTBEAT', 'CI', 'GITHUB_RUN_ID',
        'DRONE', 'GITLAB_CI', 'BITBUCKET_BUILD_NUMBER', 'JENKINS_URL',
        'CI_SERVER_NAME', 'BUILD_TAG',
    ):
        monkeypatch.delenv(key, raising=False)
    yield


# ---------------------------------------------------------------------------
# get_lock_holder
# ---------------------------------------------------------------------------


class TestGetLockHolder:
    def test_explicit_override_wins(self, monkeypatch):
        monkeypatch.setenv('LAGER_LOCK_HOLDER', 'override:abc')
        assert box_storage.get_lock_holder() == 'override:abc'

    def test_dev_fallback_is_lager_user(self, monkeypatch):
        monkeypatch.setattr(box_storage, 'get_lager_user', lambda: 'alice')
        # No CI env -> get_ci_environment returns HOST
        assert box_storage.get_lock_holder() == 'alice'

    def test_github_holder_includes_run_attempt_job_runner_pid(self, monkeypatch):
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setenv('GITHUB_RUN_ID', '999')
        monkeypatch.setenv('GITHUB_REPOSITORY', 'lager/lager')
        monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
        monkeypatch.setenv('GITHUB_JOB', 'integration')
        monkeypatch.setenv('RUNNER_NAME', 'bench-3')
        monkeypatch.setattr(os, 'getpid', lambda: 42)
        h = box_storage.get_lock_holder()
        assert h == 'ci:github:lager/lager#999-2/integration@bench-3:42'

    def test_drone_holder(self, monkeypatch):
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setenv('DRONE', 'true')
        monkeypatch.setenv('DRONE_REPO', 'org/proj')
        monkeypatch.setenv('DRONE_BUILD_NUMBER', '15')
        monkeypatch.setattr(os, 'getpid', lambda: 5)
        monkeypatch.setattr('socket.gethostname', lambda: 'runner-7')
        assert box_storage.get_lock_holder() == 'ci:drone:org/proj#15:5@runner-7'

    def test_generic_ci_fallback(self, monkeypatch):
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setattr(os, 'getpid', lambda: 11)
        monkeypatch.setattr('socket.gethostname', lambda: 'box-99')
        assert box_storage.get_lock_holder() == 'ci:generic:box-99:11'

    # The GitLab, Bitbucket and Jenkins holders were only ever exercised as
    # hand-written strings fed to format_lock_user / lock_scope. These pin the
    # producer side, so the two halves cannot drift apart unnoticed.

    def _ci_host(self, monkeypatch, pid=5, host='runner-7'):
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setattr(os, 'getpid', lambda: pid)
        monkeypatch.setattr('socket.gethostname', lambda: host)

    def test_gitlab_holder(self, monkeypatch):
        self._ci_host(monkeypatch)
        monkeypatch.setenv('CI_SERVER_NAME', 'GitLab')
        monkeypatch.setenv('CI_PROJECT_PATH', 'grp/proj')
        monkeypatch.setenv('CI_PROJECT_NAME', 'proj')
        monkeypatch.setenv('CI_PIPELINE_ID', '991')
        # A matrix job name holds a colon, so the pid suffix is the last one.
        monkeypatch.setenv('CI_JOB_NAME', 'build: [linux, 3.12]')
        holder = box_storage.get_lock_holder()
        assert holder == 'ci:gitlab:grp/proj#991/build: [linux, 3.12]:5@runner-7'
        assert (box_storage.format_lock_user(holder)
                == 'gitlab grp/proj pipeline 991 job build: [linux, 3.12]')

    def test_gitlab_holder_falls_back_to_project_name(self, monkeypatch):
        self._ci_host(monkeypatch)
        monkeypatch.setenv('CI_SERVER_NAME', 'GitLab')
        monkeypatch.delenv('CI_PROJECT_PATH', raising=False)
        monkeypatch.setenv('CI_PROJECT_NAME', 'proj')
        monkeypatch.setenv('CI_PIPELINE_ID', '991')
        monkeypatch.setenv('CI_JOB_NAME', 'test')
        assert (box_storage.get_lock_holder()
                == 'ci:gitlab:proj#991/test:5@runner-7')

    def test_bitbucket_holder(self, monkeypatch):
        self._ci_host(monkeypatch)
        monkeypatch.setenv('BITBUCKET_BUILD_NUMBER', '77')
        monkeypatch.setenv('BITBUCKET_REPO_FULL_NAME', 'team/repo')
        monkeypatch.setenv('BITBUCKET_REPO_SLUG', 'repo')
        holder = box_storage.get_lock_holder()
        assert holder == 'ci:bitbucket:team/repo#77:5@runner-7'
        assert box_storage.format_lock_user(holder) == 'bitbucket team/repo build 77'

    def test_bitbucket_holder_falls_back_to_repo_slug(self, monkeypatch):
        self._ci_host(monkeypatch)
        monkeypatch.setenv('BITBUCKET_BUILD_NUMBER', '77')
        monkeypatch.delenv('BITBUCKET_REPO_FULL_NAME', raising=False)
        monkeypatch.setenv('BITBUCKET_REPO_SLUG', 'repo')
        assert box_storage.get_lock_holder() == 'ci:bitbucket:repo#77:5@runner-7'

    def test_jenkins_holder(self, monkeypatch):
        self._ci_host(monkeypatch)
        monkeypatch.setenv('BUILD_TAG', 'jenkins-main-42')
        holder = box_storage.get_lock_holder()
        assert holder == 'ci:jenkins:jenkins-main-42:5@runner-7'
        assert box_storage.format_lock_user(holder) == 'jenkins jenkins-main-42'
        # The pid is the only thing two commands of one build differ in.
        assert box_storage.lock_scope(holder) == 'ci:jenkins:jenkins-main-42@runner-7'

    def test_matrix_safety_pid_differentiates(self, monkeypatch):
        # Two "processes" with otherwise-identical GitHub matrix env still
        # get distinct holders because pid differs.
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setenv('GITHUB_RUN_ID', '1')
        monkeypatch.setenv('GITHUB_REPOSITORY', 'r')
        monkeypatch.setenv('GITHUB_JOB', 'j')
        monkeypatch.setenv('RUNNER_NAME', 'rn')

        monkeypatch.setattr(os, 'getpid', lambda: 100)
        h1 = box_storage.get_lock_holder()
        monkeypatch.setattr(os, 'getpid', lambda: 200)
        h2 = box_storage.get_lock_holder()
        assert h1 != h2


# ---------------------------------------------------------------------------
# format_lock_user (new CI cases)
# ---------------------------------------------------------------------------


class TestFormatLockUserNew:
    def test_github_human_readable(self):
        out = box_storage.format_lock_user(
            'ci:github:lager/lager#999-2/integration@bench-3:42'
        )
        assert out == 'github lager/lager run 999 job integration on bench-3'

    def test_drone_human_readable(self):
        out = box_storage.format_lock_user('ci:drone:org/proj#15:5@runner-7')
        assert out == 'drone org/proj build 15'

    def test_generic_human_readable(self):
        out = box_storage.format_lock_user('ci:generic:box-99:11')
        assert out == 'ci on box-99'

    def test_gitlab_human_readable(self):
        # CI_PROJECT_PATH is always <group>/<project>, so the project holds a
        # '/' of its own; only the '/' after '#<pipeline>' starts the job.
        out = box_storage.format_lock_user('ci:gitlab:grp/proj#991/test:5@runner-7')
        assert out == 'gitlab grp/proj pipeline 991 job test'

    def test_gitlab_project_without_group(self):
        out = box_storage.format_lock_user('ci:gitlab:proj#991/test:5@runner-7')
        assert out == 'gitlab proj pipeline 991 job test'

    def test_gitlab_job_name_with_a_colon(self):
        out = box_storage.format_lock_user(
            'ci:gitlab:grp/proj#991/build: [linux]:5@runner-7')
        assert out == 'gitlab grp/proj pipeline 991 job build: [linux]'

    def test_bitbucket_human_readable(self):
        out = box_storage.format_lock_user('ci:bitbucket:team/repo#77:5@runner-7')
        assert out == 'bitbucket team/repo build 77'

    def test_jenkins_human_readable(self):
        out = box_storage.format_lock_user('ci:jenkins:jenkins-main-42:5@runner-7')
        assert out == 'jenkins jenkins-main-42'

    def test_malformed_github_holder_falls_back_to_raw(self):
        # partition() never raises, so malformed strings used to render as
        # 'github  run ' garbage instead of hitting the fallback.
        for raw in ('ci:github:weird', 'ci:github:#123/job@r:9', 'ci:github:repo#'):
            assert box_storage.format_lock_user(raw) == raw

    def test_unknown_provider_passes_through(self):
        out = box_storage.format_lock_user('ci:mystery:whatever')
        assert out == 'ci:mystery:whatever'

    def test_reservation_prefix_still_works(self):
        out = box_storage.format_lock_user('dashboard:abc:user@example.com')
        assert out == 'user@example.com'


# ---------------------------------------------------------------------------
# default_lock_wait_seconds
# ---------------------------------------------------------------------------


class TestDefaultLockWaitSeconds:
    def test_dev_default_is_zero(self, monkeypatch):
        monkeypatch.setattr(
            'cli.context.ci_detection.get_ci_environment',
            lambda: CIEnvironment.HOST,
        )
        assert box_storage.default_lock_wait_seconds() == 0

    def test_ci_default_is_1800(self, monkeypatch):
        monkeypatch.setattr(
            'cli.context.ci_detection.get_ci_environment',
            lambda: CIEnvironment.GITHUB,
        )
        assert box_storage.default_lock_wait_seconds() == 1800

    def test_env_override_wins(self, monkeypatch):
        monkeypatch.setenv('LAGER_LOCK_WAIT', '42')
        assert box_storage.default_lock_wait_seconds() == 42

    def test_env_garbage_falls_back_to_dev(self, monkeypatch):
        monkeypatch.setenv('LAGER_LOCK_WAIT', 'not-an-int')
        monkeypatch.setattr(
            'cli.context.ci_detection.get_ci_environment',
            lambda: CIEnvironment.HOST,
        )
        assert box_storage.default_lock_wait_seconds() == 0

    def test_env_garbage_in_ci_keeps_the_ci_wait_and_warns(self, monkeypatch, capsys):
        # It used to give 0 in CI too, turning a job that should queue for
        # the box into one that failed on first contact.
        monkeypatch.setattr(box_storage, '_lock_wait_warned', False)
        monkeypatch.setenv('LAGER_LOCK_WAIT', 'thirty')
        monkeypatch.setattr(
            'cli.context.ci_detection.get_ci_environment',
            lambda: CIEnvironment.GITHUB,
        )
        assert box_storage.default_lock_wait_seconds() == 1800
        assert 'LAGER_LOCK_WAIT' in capsys.readouterr().err

    def test_env_garbage_warns_once_per_process(self, monkeypatch, capsys):
        monkeypatch.setattr(box_storage, '_lock_wait_warned', False)
        monkeypatch.setenv('LAGER_LOCK_WAIT', 'thirty')
        box_storage.default_lock_wait_seconds()
        box_storage.default_lock_wait_seconds()
        assert capsys.readouterr().err.count('LAGER_LOCK_WAIT') == 1


# ---------------------------------------------------------------------------
# default_auto_holder_type
# ---------------------------------------------------------------------------


class TestDefaultAutoHolderType:
    """Shared by `lager python` and the admin commands: 'ci' under any CI
    provider, 'ephemeral' on a dev machine. (Regression: `lager python`
    used to tag interactive dev runs as 'ci'.)"""

    def test_dev_is_ephemeral(self):
        assert box_storage.default_auto_holder_type() == 'ephemeral'

    def test_ci_is_ci(self, monkeypatch):
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setenv('GITHUB_RUN_ID', '999')
        assert box_storage.default_auto_holder_type() == 'ci'


# ---------------------------------------------------------------------------
# acquire_box_lock
# ---------------------------------------------------------------------------


class TestAcquireBoxLock:
    @pytest.fixture(autouse=True)
    def _box_unlocked_on_get(self, monkeypatch):
        # acquire_box_lock now GETs /lock before POSTing (so a pre-existing
        # lock of ours is never re-acquired). Default every test to "box is
        # unlocked"; tests for the already_ours path override this.
        monkeypatch.setattr(
            requests, 'get',
            lambda *a, **k: _FakeResp(200, {'locked': False}),
        )

    def test_preexisting_own_lock_returns_already_ours_without_post(self, monkeypatch):
        # The guarantee: a lock we already hold (e.g. `lager boxes lock`)
        # must not even be POSTed to — a re-acquire would let the server
        # rewrite holder_type/ttl, and old servers would misreport it as
        # freshly acquired (and we'd release it on exit).
        monkeypatch.setattr(
            requests, 'get',
            lambda *a, **k: _FakeResp(200, {
                'locked': True, 'user': 'alice',
                'holder_type': 'user', 'ttl_seconds': None,
            }),
        )

        def no_post(*a, **k):
            raise AssertionError('must not POST /lock over our own lock')

        monkeypatch.setattr(requests, 'post', no_post)
        state, data = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0,
        )
        assert state == 'already_ours'
        assert data['holder_type'] == 'user'

    def test_old_server_response_without_previous_user_is_acquired(self, monkeypatch):
        # Old servers don't echo previous_user at all. Since the GET above
        # said "unlocked", a 200 here means we genuinely created the lock.
        responses = iter([_FakeResp(200, {'locked': True, 'user': 'alice'})])
        monkeypatch.setattr(requests, 'post', lambda *a, **k: next(responses))
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0,
        )
        assert state == 'acquired'

    def test_get_transport_error_falls_through_to_post(self, monkeypatch):
        def get_boom(*a, **k):
            raise requests.exceptions.ConnectionError('nope')

        monkeypatch.setattr(requests, 'get', get_boom)
        monkeypatch.setattr(
            requests, 'post',
            lambda *a, **k: _FakeResp(200, {'locked': True, 'user': 'alice', 'previous_user': None}),
        )
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0,
        )
        assert state == 'acquired'

    def test_acquired_when_previous_user_differs(self, monkeypatch):
        responses = iter([_FakeResp(200, {'locked': True, 'user': 'alice', 'previous_user': None})])
        monkeypatch.setattr(requests, 'post', lambda *a, **k: next(responses))
        state, data = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0,
        )
        assert state == 'acquired'
        assert data['user'] == 'alice'

    def test_already_ours_when_previous_user_matches(self, monkeypatch):
        responses = iter([_FakeResp(200, {'locked': True, 'user': 'alice', 'previous_user': 'alice'})])
        monkeypatch.setattr(requests, 'post', lambda *a, **k: next(responses))
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0,
        )
        assert state == 'already_ours'

    def test_409_fail_fast_exits_locked(self, monkeypatch):
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(
            409, {'error': 'locked', 'lock': {'user': 'bob'}},
        ))
        with pytest.raises(SystemExit) as exc:
            box_storage.acquire_box_lock(
                '10.0.0.1', 'lab-box', 'alice', wait_seconds=0, quiet=True,
            )
        assert exc.value.code == 6  # exit_codes.LOCKED

    @pytest.mark.parametrize('status', [404, 500])
    def test_no_lock_api_exits_1_by_default(self, monkeypatch, status):
        # The admin commands keep refusing a box that cannot take a lock.
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(status))
        with pytest.raises(SystemExit) as exc:
            box_storage.acquire_box_lock(
                '10.0.0.1', 'lab-box', 'alice', wait_seconds=0, quiet=True,
            )
        assert exc.value.code == 1

    @pytest.mark.parametrize('status', [404, 500])
    def test_no_lock_api_with_fail_open_runs_unlocked(self, monkeypatch, capsys, status):
        # `lager ssh` passes fail_open: an image without the lock API (404),
        # or a lock server that errors, still gets a shell, with a warning.
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(status))
        state, data = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0, fail_open=True,
        )
        assert (state, data) == ('unreachable', None)
        assert 'continuing without a lock' in capsys.readouterr().err

    def test_fail_open_still_refuses_a_foreign_lock(self, monkeypatch):
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(
            409, {'error': 'locked', 'lock': {'user': 'bob'}},
        ))
        with pytest.raises(SystemExit) as exc:
            box_storage.acquire_box_lock(
                '10.0.0.1', 'lab-box', 'alice',
                wait_seconds=0, quiet=True, fail_open=True,
            )
        assert exc.value.code == 6  # exit_codes.LOCKED

    def test_409_then_200_with_wait(self, monkeypatch):
        responses = iter([
            _FakeResp(409, {'lock': {'user': 'bob'}}),
            _FakeResp(409, {'lock': {'user': 'bob'}}),
            _FakeResp(200, {'locked': True, 'user': 'alice', 'previous_user': None}),
        ])
        monkeypatch.setattr(requests, 'post', lambda *a, **k: next(responses))
        monkeypatch.setattr('time.sleep', lambda _s: None)
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice',
            wait_seconds=60, poll=0.01, quiet=True,
        )
        assert state == 'acquired'

    def test_unreachable_returns_sentinel(self, monkeypatch):
        def boom(*a, **k):
            raise requests.exceptions.ConnectionError('nope')
        monkeypatch.setattr(requests, 'post', boom)
        state, data = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0, quiet=True,
        )
        assert state == 'unreachable'
        assert data is None

    def test_sends_holder_type_and_ttl_in_payload(self, monkeypatch):
        captured = {}

        def fake_post(url, json=None, timeout=None):
            captured['url'] = url
            captured['json'] = json
            return _FakeResp(200, {'previous_user': None})

        monkeypatch.setattr(requests, 'post', fake_post)
        box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice',
            holder_type='ephemeral', ttl_seconds=None, wait_seconds=0,
        )
        assert captured['url'] == 'http://10.0.0.1:9000/lock'
        assert captured['json']['user'] == 'alice'
        assert captured['json']['holder_type'] == 'ephemeral'
        assert captured['json']['ttl_seconds'] is None


# ---------------------------------------------------------------------------
# release_box_lock & heartbeat_box_lock
# ---------------------------------------------------------------------------


class TestReleaseBoxLock:
    def test_success_returns_true(self, monkeypatch):
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(200))
        assert box_storage.release_box_lock('10.0.0.1', 'alice') is True

    def test_403_returns_false_but_does_not_raise(self, monkeypatch):
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(403, {'error': 'no'}))
        assert box_storage.release_box_lock('10.0.0.1', 'alice') is False

    def test_connection_error_returns_false(self, monkeypatch):
        def boom(*a, **k):
            raise requests.exceptions.ConnectionError('nope')
        monkeypatch.setattr(requests, 'post', boom)
        assert box_storage.release_box_lock('10.0.0.1', 'alice') is False

    def test_hits_unlock_endpoint(self, monkeypatch):
        captured = {}

        def fake_post(url, json=None, timeout=None):
            captured['url'] = url
            return _FakeResp(200)

        monkeypatch.setattr(requests, 'post', fake_post)
        box_storage.release_box_lock('10.0.0.1', 'alice')
        assert captured['url'] == 'http://10.0.0.1:9000/unlock'


class TestHeartbeatBoxLock:
    def test_200_returns_true(self, monkeypatch):
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(200))
        assert box_storage.heartbeat_box_lock('10.0.0.1', 'alice') is True

    def test_404_returns_false(self, monkeypatch):
        monkeypatch.setattr(requests, 'post', lambda *a, **k: _FakeResp(404))
        assert box_storage.heartbeat_box_lock('10.0.0.1', 'alice') is False

    def test_transport_error_returns_false(self, monkeypatch):
        def boom(*a, **k):
            raise requests.exceptions.Timeout('slow')
        monkeypatch.setattr(requests, 'post', boom)
        assert box_storage.heartbeat_box_lock('10.0.0.1', 'alice') is False

    def test_hits_heartbeat_endpoint(self, monkeypatch):
        captured = {}

        def fake_post(url, json=None, timeout=None):
            captured['url'] = url
            captured['json'] = json
            return _FakeResp(200)

        monkeypatch.setattr(requests, 'post', fake_post)
        box_storage.heartbeat_box_lock('10.0.0.1', 'alice')
        assert captured['url'] == 'http://10.0.0.1:9000/lock/heartbeat'
        assert captured['json'] == {'user': 'alice'}


# ---------------------------------------------------------------------------
# auto_lock_around_command  (context manager used by install/uninstall/
# install-wheel) + auto_lock_acquire_for_command (imperative variant used
# by update).
# ---------------------------------------------------------------------------


class TestAutoLockAroundCommand:
    """Context-manager helper. Verifies the full happy-path lifecycle
    (acquire on enter, heartbeat starts, release on exit) plus a few
    edge cases (LAGER_AUTO_LOCK_DISABLE, already_ours, unreachable)."""

    def test_acquires_on_enter_and_releases_on_exit(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: (calls.append(('acquire', a, k)) or ('acquired', {})),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: calls.append(('release', a, k)) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        # Skip the heartbeat thread for determinism.
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ) as (holder, state):
            assert holder == 'test-holder'
            assert state == 'acquired'

        kinds = [c[0] for c in calls]
        assert kinds == ['acquire', 'release']

    def test_release_fires_on_exception(self, monkeypatch):
        released = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('acquired', {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )

        with pytest.raises(RuntimeError):
            with box_storage.auto_lock_around_command(
                '10.0.0.1', 'lab-box', 'install',
            ):
                raise RuntimeError("oops")

        assert len(released) == 1, "release must run on exception unwind"

    def test_release_fires_on_systemexit(self, monkeypatch):
        # `ctx.exit(1)` raises SystemExit inside the with-block. The lock
        # release must still run.
        released = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('acquired', {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )

        with pytest.raises(SystemExit):
            with box_storage.auto_lock_around_command(
                '10.0.0.1', 'lab-box', 'install',
            ):
                raise SystemExit(1)
        assert len(released) == 1

    def test_disabled_via_env_yields_disabled_state(self, monkeypatch):
        # The LAGER_AUTO_LOCK_DISABLE escape hatch must skip the acquire
        # entirely and yield state="disabled".
        monkeypatch.setenv('LAGER_AUTO_LOCK_DISABLE', '1')

        def boom(*a, **k):
            raise AssertionError("acquire must not be called when disabled")

        monkeypatch.setattr(box_storage, 'acquire_box_lock', boom)
        monkeypatch.setattr(box_storage, 'release_box_lock', boom)
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ) as (_holder, state):
            assert state == 'disabled'

    def test_already_ours_does_not_release(self, monkeypatch):
        # When a user lock from `lager boxes lock` already exists with the
        # SAME holder, acquire_box_lock returns ("already_ours", ...) and
        # we must NOT release on exit — the user lock has to survive.
        released = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('already_ours', {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ) as (_holder, state):
            assert state == 'already_ours'

        assert released == [], "must not release a pre-existing user lock"

    def test_atexit_handler_unregistered_after_release(self, monkeypatch):
        # One process can take many locks (test suites, scripts); spent
        # release handlers must not accumulate in atexit.
        import atexit as real_atexit
        unregistered = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock', lambda *a, **k: ('acquired', {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock', lambda *a, **k: True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )
        monkeypatch.setattr(
            real_atexit, 'unregister', lambda fn: unregistered.append(fn),
        )

        with box_storage.auto_lock_around_command('10.0.0.1', 'lab-box', 'install'):
            pass
        assert len(unregistered) == 1

        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update',
        )
        release()
        assert len(unregistered) == 2

    def test_already_ours_with_ttl_heartbeats_but_never_releases(self, monkeypatch):
        # Resuming a leftover ephemeral lock (crashed run): keep it alive
        # with a heartbeat so it can't TTL-expire mid-command, but still
        # never release it. The heartbeat sends the holder the box stored,
        # which ends in the pid of the process that took the lock: the box
        # renews only for that exact string.
        released = []
        renewed_as = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('already_ours',
                             {'ttl_seconds': 1800, 'user': 'test-holder:111'}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder:222',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda ip, holder, *a, **k: renewed_as.append(holder) or hb,
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ):
            pass

        hb.start.assert_called_once()
        hb.stop.assert_called_once()
        assert released == []
        assert renewed_as == ['test-holder:111']

    def test_already_ours_eternal_lock_gets_no_heartbeat(self, monkeypatch):
        # A pre-existing user lock (ttl null) needs no keep-alive.
        def no_heartbeat(*a, **k):
            raise AssertionError('must not heartbeat an eternal user lock')

        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('already_ours', {'holder_type': 'user', 'ttl_seconds': None}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock', lambda *a, **k: True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(box_storage, 'HeartbeatThread', no_heartbeat)

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ):
            pass

    def test_unreachable_box_does_not_release(self, monkeypatch):
        # If the box is unreachable, acquire_box_lock returns
        # ("unreachable", None) — we never held the lock so don't try
        # to release.
        released = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('unreachable', None),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ):
            pass

        assert released == []

    def test_passes_ci_holder_type_when_in_ci(self, monkeypatch):
        # holder_type defaults to 'ci' when running under any CI provider.
        captured = {}
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setenv('GITHUB_RUN_ID', '999')

        def fake_acquire(*args, **kwargs):
            captured.update(kwargs)
            return ('acquired', {})

        monkeypatch.setattr(box_storage, 'acquire_box_lock', fake_acquire)
        monkeypatch.setattr(
            box_storage, 'release_box_lock', lambda *a, **k: True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'gh:run-999',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ):
            pass

        assert captured['holder_type'] == 'ci'


class TestLockSessionDissolve:
    """`lager uninstall` removes the lager container — the process serving
    the :9000 lock API its own lock lives in — partway through its run.
    dissolve() is how it says so: stop heartbeating, skip the release.

    Every OTHER caller (install, install-wheel, lager python) must be
    unaffected, which the untouched tests above assert by never calling it.
    """

    @staticmethod
    def _patch_lock(monkeypatch, heartbeat, released, state='acquired', lock_data=None):
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: (state, lock_data if lock_data is not None else {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(box_storage, 'HeartbeatThread', lambda *a, **k: heartbeat)

    def test_dissolve_stops_heartbeat_and_skips_release(self, monkeypatch):
        released = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        self._patch_lock(monkeypatch, hb, released)

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'uninstall',
        ) as session:
            hb.start.assert_called_once()
            session.dissolve()
            # Stopped INSIDE the block: the point is that no heartbeat is
            # attempted over the rest of the command, not merely that the
            # thread is tidied up at exit (the finally already did that).
            assert hb.stop.called, 'dissolve must stop the heartbeat immediately'

        assert released == [], 'must not POST a release to a deleted server'

    def test_dissolve_is_idempotent(self, monkeypatch):
        released = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        self._patch_lock(monkeypatch, hb, released)

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'uninstall',
        ) as session:
            session.dissolve()
            session.dissolve()
            session.dissolve()

        assert released == []

    def test_dissolve_unregisters_the_atexit_fallback(self, monkeypatch):
        # The atexit handler is the release path for signals and os._exit.
        # Left registered, it would fire the doomed POST at interpreter
        # shutdown — exactly what dissolve exists to avoid.
        import atexit as real_atexit
        unregistered = []
        released = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        self._patch_lock(monkeypatch, hb, released)
        monkeypatch.setattr(
            real_atexit, 'unregister', lambda fn: unregistered.append(fn),
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'uninstall',
        ) as session:
            session.dissolve()
            assert len(unregistered) == 1

        # The finally's _safe_release is a no-op now, so it must not
        # unregister a second time.
        assert len(unregistered) == 1

    def test_dissolve_stops_heartbeat_of_a_resumed_lock(self, monkeypatch):
        # Resumed ephemeral lock (state 'already_ours' with a TTL) gets a
        # heartbeat but is never released. Uninstall can still be the
        # command that deletes the server, so dissolve must silence it.
        released = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        self._patch_lock(
            monkeypatch, hb, released,
            state='already_ours', lock_data={'ttl_seconds': 1800},
        )

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'uninstall',
        ) as session:
            session.dissolve()
            assert hb.stop.called

        assert released == []

    def test_dissolve_is_a_noop_under_the_disable_escape_hatch(self, monkeypatch):
        # LAGER_AUTO_LOCK_DISABLE skips the acquire entirely; the yielded
        # handle must still answer dissolve() rather than AttributeError.
        monkeypatch.setenv('LAGER_AUTO_LOCK_DISABLE', '1')

        def boom(*a, **k):
            raise AssertionError('no lock is held when disabled')

        monkeypatch.setattr(box_storage, 'acquire_box_lock', boom)
        monkeypatch.setattr(box_storage, 'release_box_lock', boom)
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'uninstall',
        ) as session:
            assert session.state == 'disabled'
            session.dissolve()

    def test_session_still_unpacks_as_holder_state(self, monkeypatch):
        # Guards the callers (and tests) written against the old tuple
        # yield: the handle grew a method, it did not change shape.
        released = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        self._patch_lock(monkeypatch, hb, released)

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
        ) as (holder, state):
            assert (holder, state) == ('test-holder', 'acquired')

        assert len(released) == 1, 'a session nobody dissolved still releases'


class TestAutoLockAcquireForCommand:
    """Imperative variant used by update.py. Same lifecycle guarantees as
    the context manager, but the release callable is returned to the
    caller and we register an atexit hook as a fallback."""

    def test_returns_callable_that_releases(self, monkeypatch):
        released = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('acquired', {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )

        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update',
        )
        assert release.state == 'acquired'
        release()
        assert len(released) == 1

    def test_release_is_idempotent(self, monkeypatch):
        # Long-running commands often have multiple cleanup paths
        # (explicit release + atexit). Calling release() more than
        # once must NOT double-release.
        released = []
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('acquired', {}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )

        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update',
        )
        release()
        release()
        release()
        assert len(released) == 1, "release must be idempotent"

    def test_disabled_returns_noop(self, monkeypatch):
        monkeypatch.setenv('LAGER_AUTO_LOCK_DISABLE', '1')

        def boom(*a, **k):
            raise AssertionError("acquire must not be called when disabled")

        monkeypatch.setattr(box_storage, 'acquire_box_lock', boom)
        monkeypatch.setattr(box_storage, 'release_box_lock', boom)

        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update',
        )
        assert release.state == 'disabled'
        release()  # no-op; must not raise

    def test_already_ours_with_ttl_heartbeats_but_never_releases(self, monkeypatch):
        released = []
        renewed_as = []
        hb = mock.Mock(start=mock.Mock(), stop=mock.Mock())
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('already_ours',
                             {'ttl_seconds': 1800, 'user': 'test-holder:111'}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: released.append(a) or True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder:222',
        )
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda ip, holder, *a, **k: renewed_as.append(holder) or hb,
        )

        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update',
        )
        assert release.state == 'already_ours'
        hb.start.assert_called_once()
        release()
        hb.stop.assert_called_once()
        assert released == [], "must not release a resumed lock"
        assert renewed_as == ['test-holder:111'], "must renew as the stored holder"

    def test_already_ours_eternal_lock_gets_no_heartbeat(self, monkeypatch):
        def no_heartbeat(*a, **k):
            raise AssertionError('must not heartbeat an eternal user lock')

        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: ('already_ours', {'holder_type': 'user', 'ttl_seconds': None}),
        )
        monkeypatch.setattr(
            box_storage, 'release_box_lock', lambda *a, **k: True,
        )
        monkeypatch.setattr(
            box_storage, 'get_lock_holder', lambda: 'test-holder',
        )
        monkeypatch.setattr(box_storage, 'HeartbeatThread', no_heartbeat)

        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update',
        )
        release()  # stops nothing, releases nothing; must not raise


# ---------------------------------------------------------------------------
# HeartbeatThread warning threshold
# ---------------------------------------------------------------------------


def _drive(thread, attempts):
    """Run ``thread``'s loop for exactly ``attempts`` renewal attempts.

    Patches the stop event's wait so no wall-clock time passes: it returns
    False (keep going) until the budget is spent, then True (stop).
    """
    seen = {'n': 0}

    def fast_wait(_seconds):
        seen['n'] += 1
        return seen['n'] > attempts

    with mock.patch.object(thread._stop_event, 'wait', side_effect=fast_wait):
        thread.start()
        thread.join(timeout=5.0)
    assert not thread.is_alive()


class TestHeartbeatWarningThreshold:
    """The warning has to mean something.

    Interval is 60s against a 1800s TTL, so one failed renewal has spent
    1/30th of the budget. Warning on it made `lager install` — which replaces
    the container serving the lock API, guaranteeing minutes of failures —
    print a scary line on every successful run.
    """

    def test_a_short_outage_says_nothing(self, monkeypatch, capsys):
        # 5 minutes of failures against a 30 minute TTL: 25 minutes of margin
        # left. This is the `lager install` container-rebuild window.
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread(
            '10.0.0.1', 'alice', 60, warn_label='install lock heartbeat',
            ttl_seconds=1800,
        )
        _drive(t, attempts=5)
        assert capsys.readouterr().err == ''

    def test_it_warns_once_the_lock_is_actually_at_risk(self, monkeypatch, capsys):
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread(
            '10.0.0.1', 'alice', 60, warn_label='install lock heartbeat',
            ttl_seconds=1800,
        )
        _drive(t, attempts=15)  # 15 * 60s == 900s == half of 1800
        err = capsys.readouterr().err
        assert 'install lock heartbeat' in err
        # The elapsed time is the number that tells you whether to worry, so
        # it has to be in the message rather than "relying on server TTL".
        assert '15m' in err and '30m' in err

    def test_it_warns_only_once_per_outage(self, monkeypatch, capsys):
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread(
            '10.0.0.1', 'alice', 60, ttl_seconds=1800,
        )
        _drive(t, attempts=40)
        assert capsys.readouterr().err.count('Warning:') == 1

    def test_a_successful_renewal_rearms_the_warning(self, monkeypatch, capsys):
        # Fail long enough to warn, recover, then fail that long again. A box
        # that keeps dropping out should be reported each time it gets close,
        # not silenced for the rest of the process.
        results = [False] * 15 + [True] + [False] * 15
        it = iter(results)
        monkeypatch.setattr(
            box_storage, 'heartbeat_box_lock', lambda *a, **k: next(it, False),
        )
        t = box_storage.HeartbeatThread(
            '10.0.0.1', 'alice', 60, ttl_seconds=1800,
        )
        _drive(t, attempts=len(results))
        assert capsys.readouterr().err.count('Warning:') == 2

    def test_an_eternal_lock_falls_back_to_a_failure_count(self, monkeypatch, capsys):
        # ttl_seconds=None (a --detach run) cannot expire, so there is no
        # deadline to measure against — but a box that has been unreachable
        # for five straight attempts is still worth saying out loud.
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)

        quiet = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=None)
        _drive(quiet, attempts=4)
        assert capsys.readouterr().err == ''

        loud = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=None)
        _drive(loud, attempts=5)
        err = capsys.readouterr().err
        assert 'may be unreachable' in err
        assert 'will expire' not in err  # it cannot; don't claim otherwise

    def test_failures_never_stop_the_thread(self, monkeypatch):
        calls = []

        def flaky(*_a, **_k):
            calls.append(1)
            raise RuntimeError('network down')

        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', flaky)
        t = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=1800)
        _drive(t, attempts=20)
        assert len(calls) == 20


class TestFormatDuration:
    @pytest.mark.parametrize('seconds,expected', [
        (0, '0s'),
        (45, '45s'),
        (60, '1m'),
        (90, '1m30s'),
        (900, '15m'),
        (1800, '30m'),
        (3600, '1h'),
        (5400, '1h30m'),
    ])
    def test_shortest_honest_unit(self, seconds, expected):
        assert box_storage._format_duration(seconds) == expected


class TestHeartbeatPause:
    """`lager install` takes the lock server down on purpose and brings it
    back. Renewals across that window cannot succeed, so counting them is
    how a healthy install came to warn that its lock was about to expire.
    """

    def test_paused_renewals_are_not_attempted(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            box_storage, 'heartbeat_box_lock',
            lambda *a, **k: calls.append(1) or True,
        )
        t = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=1800)
        t.pause()
        _drive(t, attempts=10)
        assert calls == [], 'a paused heartbeat must not POST at all'

    def test_a_paused_outage_never_warns_however_long(self, monkeypatch, capsys):
        # 200 * 60s == 200 minutes against a 30 minute TTL. Unpaused this
        # would warn many times over; the whole point is that it doesn't.
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=1800)
        t.pause()
        _drive(t, attempts=200)
        assert capsys.readouterr().err == ''

    def test_unpause_resets_the_failure_window(self, monkeypatch, capsys):
        # Failures accrued before the pause must not be added to failures
        # after it: the pause is a declared outage, not a continuation.
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=1800)
        _drive(t, attempts=14)          # one short of the 15-failure threshold
        assert capsys.readouterr().err == ''
        t.pause()
        t.unpause()

        after = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=1800)
        after._consecutive_failures = t._consecutive_failures
        _drive(after, attempts=14)      # 14 more; 28 total, but the count reset
        assert capsys.readouterr().err == ''

    def test_renewals_resume_after_unpause(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            box_storage, 'heartbeat_box_lock',
            lambda *a, **k: calls.append(1) or True,
        )
        t = box_storage.HeartbeatThread('10.0.0.1', 'alice', 60, ttl_seconds=1800)
        t.pause()
        t.unpause()
        _drive(t, attempts=3)
        assert len(calls) == 3


class TestLockSessionSuspended:
    def _session(self, heartbeat, *, acquired=True, monkeypatch=None):
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: (('acquired', {}) if acquired else ('unreachable', None)),
        )
        monkeypatch.setattr(box_storage, 'release_box_lock', lambda *a, **k: True)
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread', lambda *a, **k: heartbeat)
        return box_storage.auto_lock_around_command('10.0.0.1', 'lab-box', 'install')

    def test_suspended_pauses_and_resumes(self, monkeypatch):
        hb = mock.Mock()
        with self._session(hb, monkeypatch=monkeypatch) as session:
            assert hb.pause.call_count == 0
            with session.suspended():
                assert hb.pause.call_count == 1
                assert hb.unpause.call_count == 0
            assert hb.unpause.call_count == 1

    def test_it_resumes_even_when_the_body_raises(self, monkeypatch):
        hb = mock.Mock()
        with self._session(hb, monkeypatch=monkeypatch) as session:
            with pytest.raises(RuntimeError):
                with session.suspended():
                    raise RuntimeError('deploy blew up')
            assert hb.unpause.call_count == 1

    def test_a_dissolved_session_is_not_resumed(self, monkeypatch):
        # If the server went away for good mid-window there is nothing to
        # resume against; un-pausing would just restart the failure count.
        hb = mock.Mock()
        with self._session(hb, monkeypatch=monkeypatch) as session:
            with session.suspended():
                session.dissolve()
        assert hb.unpause.call_count == 0

    def test_suspend_is_a_no_op_without_a_lock(self, monkeypatch):
        # 'unreachable' takes no lock and starts no heartbeat; a caller that
        # suspends must not crash under it.
        def no_heartbeat(*a, **k):
            raise AssertionError('no heartbeat should exist')

        monkeypatch.setattr(box_storage, 'HeartbeatThread', no_heartbeat)
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock', lambda *a, **k: ('unreachable', None))
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        with box_storage.auto_lock_around_command(
                '10.0.0.1', 'lab-box', 'install') as session:
            with session.suspended():
                pass

    def test_disabled_escape_hatch_supports_suspend(self, monkeypatch):
        monkeypatch.setenv('LAGER_AUTO_LOCK_DISABLE', '1')
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        with box_storage.auto_lock_around_command(
                '10.0.0.1', 'lab-box', 'install') as session:
            assert session.state == 'disabled'
            with session.suspended():
                pass


class TestInstallLockTtl:
    def test_it_outlasts_the_default_deploy_timeout(self):
        # Install spends most of the deploy window unable to renew. A TTL at
        # or under the deploy timeout would let the lock expire during a
        # normal install.
        assert box_storage.INSTALL_LOCK_TTL_SECONDS > 1800
        assert box_storage.install_lock_ttl_seconds(1800) > 1800

    def test_it_tracks_a_raised_deploy_timeout(self):
        # The whole point of deriving it: `--timeout 5400` must not leave the
        # install holding a 3600s TTL it will outlive. This is the assertion
        # a fixed constant could not make.
        assert box_storage.install_lock_ttl_seconds(5400) > 5400
        assert box_storage.install_lock_ttl_seconds(7200) > 7200

    def test_it_never_drops_below_the_floor(self):
        # A short --timeout must not shrink the TTL below what the pre/post
        # steps around the deploy need.
        assert box_storage.install_lock_ttl_seconds(60) == box_storage.INSTALL_LOCK_TTL_SECONDS

    def test_no_timeout_asks_for_a_lock_that_never_expires(self):
        # `--timeout 0` is an unbounded deploy: no finite TTL can outlast it.
        # It has to say so with the sentinel rather than with None, because
        # None is how a caller says "no opinion" and the auto-lock boundary
        # answers that with the 1800s default -- so an unbounded install held
        # a lock that could expire half an hour into a build still running.
        assert box_storage.install_lock_ttl_seconds(0) is box_storage.NO_LOCK_EXPIRY

    def test_the_boundary_tells_the_three_inputs_apart(self):
        # Unset, no-expiry, and an explicit number. The first two used to be
        # the same value, which is the whole defect.
        assert box_storage._resolve_ttl_seconds(box_storage.NO_LOCK_EXPIRY) is None
        assert box_storage._resolve_ttl_seconds(None) == box_storage.default_lock_ttl_seconds()
        assert box_storage._resolve_ttl_seconds(900) == 900

    def test_an_unbounded_install_reaches_the_box_with_a_null_ttl(self, monkeypatch):
        # End to end through the boundary, because the boundary is where the
        # two meanings collided -- asserting on the helper alone would pass
        # even if nothing downstream honored it. The box stores a null
        # ttl_seconds as "this lock does not expire".
        captured = {}

        def fake_acquire(ip, box_label, holder, **kwargs):
            captured.update(kwargs)
            return ('acquired', {})

        monkeypatch.delenv('LAGER_AUTO_LOCK_DISABLE', raising=False)
        monkeypatch.setattr(box_storage, 'acquire_box_lock', fake_acquire)
        monkeypatch.setattr(box_storage, 'release_box_lock', lambda *a, **k: True)
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')

        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'box', 'install',
            ttl_seconds=box_storage.install_lock_ttl_seconds(0),
        ):
            pass

        assert captured['ttl_seconds'] is None

    def test_it_defaults_to_the_configured_timeout(self, monkeypatch):
        monkeypatch.setenv('LAGER_INSTALL_TIMEOUT', '5400')
        assert box_storage.install_lock_ttl_seconds() > 5400

    def test_install_derives_that_ttl_and_suspends_the_deploy(self):
        # `from cli.commands.utility import install` resolves to the click
        # Command, not the module, so go through importlib for the source.
        import importlib
        import inspect
        module = importlib.import_module('cli.commands.utility.install')
        src = inspect.getsource(module)
        # Derived from the resolved timeout, never a bare constant -- passing
        # INSTALL_LOCK_TTL_SECONDS directly is the bug this guards against.
        assert 'ttl_seconds=install_lock_ttl_seconds(deploy_timeout)' in src
        assert 'ttl_seconds=INSTALL_LOCK_TTL_SECONDS' not in src
        assert 'lock_session.suspended()' in src


class TestInstallTimeoutResolution:
    """`lager install`'s deploy budget was a literal 1800 in two places, and a
    healthy build on slow hardware (an emulated guest, a throttled VM) exceeded
    it and was killed mid-build with the old container already removed. See
    issue #316.
    """

    def test_default_is_the_historical_thirty_minutes(self, monkeypatch):
        monkeypatch.delenv('LAGER_INSTALL_TIMEOUT', raising=False)
        assert box_storage.default_install_timeout_seconds() == 1800

    def test_env_var_overrides_the_default(self, monkeypatch):
        monkeypatch.setenv('LAGER_INSTALL_TIMEOUT', '5400')
        assert box_storage.default_install_timeout_seconds() == 5400

    def test_zero_means_no_timeout(self, monkeypatch):
        monkeypatch.setenv('LAGER_INSTALL_TIMEOUT', '0')
        assert box_storage.default_install_timeout_seconds() == 0

    def test_garbage_falls_back_rather_than_failing_the_install(self, monkeypatch):
        monkeypatch.setenv('LAGER_INSTALL_TIMEOUT', 'half an hour')
        assert box_storage.default_install_timeout_seconds() == 1800

    def test_negative_falls_back_instead_of_disabling_the_budget(self, monkeypatch):
        # 0 means unbounded for this setting, so clamping a negative to 0 --
        # what default_lock_wait_seconds does -- would turn a typo into an
        # install with no deadline at all.
        monkeypatch.setenv('LAGER_INSTALL_TIMEOUT', '-5')
        assert box_storage.default_install_timeout_seconds() == 1800


class TestImperativeAcquireSuspend:
    """`lager update` stops the lager container in Step 8 and rebuilds it in
    Step 9 — and that container is the process serving the :9000 lock API its
    own lock lives in. Every renewal in between fails for a reason that is not
    a fault, and a wholly successful update printed
    "update lock heartbeat has failed 5 times in a row (5m)".

    `auto_lock_around_command` already had `suspended()` for this, but update
    uses the imperative variant (its outage spans ~350 lines of branchy logic
    that cannot be re-indented under a `with` — the reason that variant
    exists), and the release callable exposed no way to declare an outage.

    This changes no lock semantics: while the server is down a renewal cannot
    succeed whether or not it is attempted, so the lock rides its TTL either
    way. Only the misreporting stops.
    """

    @staticmethod
    def _patch(monkeypatch, heartbeat, state='acquired', lock_data=None):
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: (state, lock_data if lock_data is not None else {}),
        )
        monkeypatch.setattr(box_storage, 'release_box_lock', lambda *a, **k: True)
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        monkeypatch.setattr(box_storage, 'HeartbeatThread', lambda *a, **k: heartbeat)

    def test_suspend_and_resume_pause_the_heartbeat(self, monkeypatch):
        hb = mock.Mock()
        self._patch(monkeypatch, hb)
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        assert hb.pause.call_count == 0
        release.suspend()
        assert hb.pause.call_count == 1
        assert hb.unpause.call_count == 0
        release.resume()
        assert hb.unpause.call_count == 1
        release()

    def test_context_manager_form_also_works(self, monkeypatch):
        hb = mock.Mock()
        self._patch(monkeypatch, hb)
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        with release.suspended():
            assert hb.pause.call_count == 1
            assert hb.unpause.call_count == 0
        assert hb.unpause.call_count == 1
        release()

    def test_context_manager_resumes_when_the_body_raises(self, monkeypatch):
        hb = mock.Mock()
        self._patch(monkeypatch, hb)
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        with pytest.raises(RuntimeError):
            with release.suspended():
                raise RuntimeError('rebuild blew up')
        assert hb.unpause.call_count == 1
        release()

    def test_resume_after_release_does_not_touch_the_dead_heartbeat(self, monkeypatch):
        # Update's error paths all end in ctx.exit(), whose atexit release
        # stops the heartbeat. A late resume must not reset counters on a
        # thread that is already stopped.
        hb = mock.Mock()
        self._patch(monkeypatch, hb)
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        release.suspend()
        release()
        assert hb.stop.called
        release.resume()
        assert hb.unpause.call_count == 0

    def test_suspend_is_a_no_op_when_no_lock_was_taken(self, monkeypatch):
        # 'unreachable' starts no heartbeat; a caller that declares its outage
        # unconditionally must not crash there.
        def no_heartbeat(*a, **k):
            raise AssertionError('no heartbeat should exist')

        monkeypatch.setattr(box_storage, 'HeartbeatThread', no_heartbeat)
        monkeypatch.setattr(
            box_storage, 'acquire_box_lock', lambda *a, **k: ('unreachable', None))
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        release.suspend()
        release.resume()
        with release.suspended():
            pass
        release()

    def test_disabled_escape_hatch_supports_suspend(self, monkeypatch):
        # LAGER_AUTO_LOCK_DISABLE returns a different callable entirely; it
        # must carry the same affordances or update crashes under the hatch.
        monkeypatch.setenv('LAGER_AUTO_LOCK_DISABLE', '1')
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        assert release.state == 'disabled'
        release.suspend()
        release.resume()
        with release.suspended():
            pass
        release()

    def test_a_resumed_leftover_lock_can_also_suspend(self, monkeypatch):
        # 'already_ours' with a ttl starts a heartbeat but never releases;
        # it still runs through the same container rebuild.
        hb = mock.Mock()
        self._patch(monkeypatch, hb, state='already_ours',
                    lock_data={'ttl_seconds': 1800})
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update')
        release.suspend()
        assert hb.pause.call_count == 1
        release.resume()
        assert hb.unpause.call_count == 1

    def test_update_declares_the_outage_around_its_container_rebuild(self):
        import importlib
        import inspect
        module = importlib.import_module('cli.commands.utility.update')
        src = inspect.getsource(module)
        assert '_release_update_lock.suspend()' in src
        assert '_release_update_lock.resume()' in src
        # Order matters: suspend before the containers stop, resume only once
        # wait_for_box_ready has confirmed /health on 9000 answers again.
        assert src.index('_release_update_lock.suspend()') < src.index('Step 8: Stop containers')
        assert src.index('wait_for_box_ready') < src.index('_release_update_lock.resume()')

    def test_default_ttl_outlasts_a_container_rebuild(self):
        # The lock rides its TTL across the outage (nothing can renew it), so
        # the default has to cover a rebuild. The observed worst case was
        # ~5 minutes of container-down inside a 10-minute run.
        assert box_storage._DEFAULT_LOCK_TTL_SECONDS >= 1800


class TestImperativeAcquirePassesTheTtl:
    """`auto_lock_around_command` tells the heartbeat which TTL the lock is
    living under; `auto_lock_acquire_for_command` did not, so a command using
    the imperative variant fell through to the no-TTL branch.

    `lager update` is its only caller today — install, install-wheel and
    uninstall all take the `with` form and were never affected. That is
    exactly why the two must be pinned to agree: a divergence this quiet
    survived precisely because only one command could show it.

    That branch warns after 5 consecutive failures and says "the box may be
    unreachable" — which defeats the deliberate design in
    TestHeartbeatWarningThreshold above, whose whole point is that a
    container-rebuild window is not worth reporting against a 30-minute TTL.
    It is why a wholly successful `lager update` printed
    "update lock heartbeat has failed 5 times in a row (5m)".
    """

    @staticmethod
    def _capture(monkeypatch, state='acquired', lock_data=None):
        captured = {}

        def fake_heartbeat(ip, holder, interval, **kwargs):
            captured.update(kwargs)
            return mock.Mock()

        monkeypatch.setattr(
            box_storage, 'acquire_box_lock',
            lambda *a, **k: (state, lock_data if lock_data is not None else {}),
        )
        monkeypatch.setattr(box_storage, 'release_box_lock', lambda *a, **k: True)
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        monkeypatch.setattr(box_storage, 'HeartbeatThread', fake_heartbeat)
        return captured

    def test_an_acquired_lock_passes_its_own_ttl(self, monkeypatch):
        captured = self._capture(monkeypatch)
        box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update', ttl_seconds=1800)
        assert captured['ttl_seconds'] == 1800

    def test_a_resumed_lock_passes_the_existing_ttl_not_ours(self, monkeypatch):
        # We are keeping someone else's lock alive; it expires on their clock.
        captured = self._capture(
            monkeypatch, state='already_ours', lock_data={'ttl_seconds': 600})
        box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update', ttl_seconds=1800)
        assert captured['ttl_seconds'] == 600

    def test_both_helpers_agree_for_the_same_lock(self, monkeypatch):
        # The two variants exist for indentation reasons, not behavioural
        # ones. A command should not get a different warning threshold for
        # picking one over the other.
        imperative = self._capture(monkeypatch)
        box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update', ttl_seconds=1800)
        imperative_ttl = imperative['ttl_seconds']

        contextual = self._capture(monkeypatch)
        with box_storage.auto_lock_around_command(
                '10.0.0.1', 'lab-box', 'update', ttl_seconds=1800):
            pass
        assert contextual['ttl_seconds'] == imperative_ttl == 1800

    def test_the_reported_warning_no_longer_fires(self, monkeypatch, capsys):
        # The exact case from the field: an update whose container rebuild
        # kept the lock server down for five minutes, against the default
        # 1800s TTL. 5m of a 30m budget is not worth a word.
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread(
            '10.0.0.1', 'alice', 60, warn_label='update lock heartbeat',
            ttl_seconds=box_storage._DEFAULT_LOCK_TTL_SECONDS,
        )
        _drive(t, attempts=5)
        assert capsys.readouterr().err == ''

    def test_a_genuinely_endangered_lock_still_warns_and_names_the_risk(
            self, monkeypatch, capsys):
        # The fix must not silence the real case. At half the TTL the message
        # should be about expiry, not about the box being unreachable.
        monkeypatch.setattr(box_storage, 'heartbeat_box_lock', lambda *a, **k: False)
        t = box_storage.HeartbeatThread(
            '10.0.0.1', 'alice', 60, warn_label='update lock heartbeat',
            ttl_seconds=1800,
        )
        _drive(t, attempts=15)
        err = capsys.readouterr().err
        assert 'will expire if this continues' in err
        assert 'may be unreachable' not in err


# ---------------------------------------------------------------------------
# lock_scope / _lock_held_by_self  (issue #307)
# ---------------------------------------------------------------------------


GITHUB_HOLDER = 'ci:github:lagerdata/lager#32207024869-1/hardware-tests@MASTER:{}'


class TestLockScope:
    """The pid is the only part that may differ between two commands of one job."""

    @pytest.mark.parametrize('template', [
        # Trailing pid.
        'ci:github:r/r#1-1/job@runner:{}',
        'ci:generic:bench:{}',
        # Pid mid-string, before @host -- the shape a suffix strip would miss.
        'ci:drone:org/proj#15:{}@runner-7',
        'ci:gitlab:grp/proj#991/test:{}@runner-7',
        'ci:bitbucket:team/repo#77:{}@runner-7',
        'ci:jenkins:job-main-42:{}@runner-7',
    ])
    def test_pid_does_not_change_the_scope(self, template):
        assert (box_storage.lock_scope(template.format(11))
                == box_storage.lock_scope(template.format(22222)))

    @pytest.mark.parametrize('identity', [
        'alice',
        'alice@example.com',          # an @ with no pid must survive intact
        'web:17:alice@example.com',   # dashboard reservation
        '',
        None,
    ])
    def test_non_ci_identities_pass_through_unchanged(self, identity):
        assert box_storage.lock_scope(identity) == identity

    def test_a_numeric_jenkins_build_tag_is_not_mistaken_for_the_pid(self):
        # BUILD_TAG can be all digits; only the pid run is followed by @ or EOS.
        assert (box_storage.lock_scope('ci:jenkins:42:7@host')
                == box_storage.lock_scope('ci:jenkins:42:8@host')
                == 'ci:jenkins:42@host')

    def test_different_jobs_of_one_run_stay_distinct(self):
        a = box_storage.lock_scope('ci:github:r/r#1-1/jobA@M:1')
        b = box_storage.lock_scope('ci:github:r/r#1-1/jobB@M:1')
        assert a != b

    def test_different_runs_of_one_job_stay_distinct(self):
        a = box_storage.lock_scope('ci:github:r/r#1-1/job@M:1')
        b = box_storage.lock_scope('ci:github:r/r#2-1/job@M:1')
        assert a != b


class TestLockHeldBySelf:
    """Both acquire paths must be recognised, or a job is refused its own lock."""

    def _github_env(self, monkeypatch, pid):
        monkeypatch.setenv('CI', 'true')
        monkeypatch.setenv('GITHUB_RUN_ID', '32207024869')
        monkeypatch.setenv('GITHUB_REPOSITORY', 'lagerdata/lager')
        monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
        monkeypatch.setenv('GITHUB_JOB', 'hardware-tests')
        monkeypatch.setenv('RUNNER_NAME', 'MASTER')
        monkeypatch.setattr(os, 'getpid', lambda: pid)

    def test_ci_job_recognises_its_own_lock_from_a_later_process(self, monkeypatch):
        # This is issue #307: every `lager` call is a new pid, so the second
        # command of a job was refused by the lock the first one acquired.
        self._github_env(monkeypatch, 4242)
        held = box_storage.get_lock_holder()
        self._github_env(monkeypatch, 9999)
        assert box_storage._lock_held_by_self(held)

    def test_a_different_job_in_the_same_run_is_still_refused(self, monkeypatch):
        self._github_env(monkeypatch, 1)
        monkeypatch.setenv('GITHUB_JOB', 'unit-tests')
        other = box_storage.get_lock_holder()
        monkeypatch.setenv('GITHUB_JOB', 'hardware-tests')
        assert not box_storage._lock_held_by_self(other)

    def test_a_manual_boxes_lock_is_still_recognised_under_ci(self, monkeypatch):
        # test/framework/harness.sh acquires `lager boxes lock`, which stores a
        # plain user rather than a CI holder. Fixing auto-lock must not break it.
        self._github_env(monkeypatch, 1)
        monkeypatch.setattr(box_storage, 'get_lager_user', lambda: 'ci-bench')
        assert box_storage._lock_held_by_self('ci-bench')

    def test_lager_lock_holder_override_now_matches(self, monkeypatch):
        # The override existed but could never satisfy the old comparison.
        monkeypatch.setenv('LAGER_LOCK_HOLDER', 'shared-matrix-identity')
        assert box_storage._lock_held_by_self('shared-matrix-identity')

    def test_dev_machine_own_lock(self, monkeypatch):
        monkeypatch.setattr(box_storage, 'get_lager_user', lambda: 'alice')
        assert box_storage._lock_held_by_self('alice')

    def test_a_genuinely_foreign_holder_is_refused(self, monkeypatch):
        monkeypatch.setattr(box_storage, 'get_lager_user', lambda: 'alice')
        assert not box_storage._lock_held_by_self('bob')
        assert not box_storage._lock_held_by_self('ci:github:r/r#9-1/j@rn:5')


class TestCheckBoxLock:
    """The refusal path itself, which had no coverage before #307."""

    @pytest.fixture(autouse=True)
    def _no_gateway(self, monkeypatch):
        monkeypatch.setattr(box_storage, '_gateway_kwargs', lambda ip: {})
        monkeypatch.setattr(box_storage, '_check_gateway', lambda resp, ip: resp)
        box_storage._lock_check_unsupported_warned.clear()

    def _locked_by(self, monkeypatch, holder):
        monkeypatch.setattr(
            requests, 'get',
            lambda *a, **k: _FakeResp(200, {'locked': True, 'user': holder}))

    def test_a_job_is_not_refused_its_own_lock(self, monkeypatch):
        monkeypatch.setenv('LAGER_LOCK_HOLDER', 'mine')
        self._locked_by(monkeypatch, 'mine')
        box_storage._check_box_lock('10.0.0.1', 'MASTER')   # must not raise

    def test_a_foreign_lock_still_exits_locked(self, monkeypatch, capsys):
        monkeypatch.setattr(box_storage, 'get_lager_user', lambda: 'alice')
        self._locked_by(monkeypatch, 'bob')
        with pytest.raises(SystemExit) as exc:
            box_storage._check_box_lock('10.0.0.1', 'MASTER')
        assert exc.value.code == 6  # exit_codes.LOCKED
        assert 'locked by' in capsys.readouterr().err

    def test_an_unlocked_box_passes(self, monkeypatch):
        monkeypatch.setattr(
            requests, 'get', lambda *a, **k: _FakeResp(200, {'locked': False}))
        box_storage._check_box_lock('10.0.0.1', 'MASTER')

    def test_an_old_image_warns_once_instead_of_refusing(self, monkeypatch, capsys):
        monkeypatch.setattr(requests, 'get', lambda *a, **k: _FakeResp(404))
        box_storage._check_box_lock('10.0.0.1', 'MASTER')
        assert 'without lock support' in capsys.readouterr().err
        box_storage._check_box_lock('10.0.0.1', 'MASTER')
        assert capsys.readouterr().err == ''


# ---------------------------------------------------------------------------
# The acquire path must recognise our own lock too  (issue #307, second half)
# ---------------------------------------------------------------------------


CI_HOLDER = 'ci:github:lagerdata/lager#32408637976-1/hardware-tests@MASTER:{}'


class TestAcquireRecognisesOurOwnLockAcrossProcesses:
    """Fixing only the refusal check turned a fast failure into a 30-minute stall.

    `_check_box_lock` stopped refusing, so commands proceeded to
    `acquire_box_lock` -- which compared the stored holder to `holder` by raw
    equality at three points. None could match across processes, so every
    command fell through to the wait loop and blocked for `LAGER_LOCK_WAIT`,
    1800s under CI. On the bench that read as a 15-minute step timeout and a
    19-minute cleanup rather than as a lock problem.
    """

    def _no_post(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError('must not POST over a lock we already hold')
        monkeypatch.setattr(requests, 'post', boom)

    def _no_sleep(self, monkeypatch):
        # `time` is imported inside acquire_box_lock, so patch it at source.
        def boom(_):
            raise AssertionError('must not wait on a lock we already hold')
        monkeypatch.setattr('time.sleep', boom)

    def test_preexisting_own_ci_lock_is_ours_despite_a_different_pid(self, monkeypatch):
        monkeypatch.setattr(
            requests, 'get',
            lambda *a, **k: _FakeResp(200, {'locked': True,
                                            'user': CI_HOLDER.format(4242)}))
        self._no_post(monkeypatch)
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'MASTER', CI_HOLDER.format(9999), wait_seconds=0)
        assert state == 'already_ours'

    def test_previous_user_from_another_pid_is_ours(self, monkeypatch):
        monkeypatch.setattr(
            requests, 'get', lambda *a, **k: _FakeResp(200, {'locked': False}))
        monkeypatch.setattr(
            requests, 'post',
            lambda *a, **k: _FakeResp(200, {'locked': True,
                                            'user': CI_HOLDER.format(9999),
                                            'previous_user': CI_HOLDER.format(4242)}))
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'MASTER', CI_HOLDER.format(9999), wait_seconds=0)
        assert state == 'already_ours'

    def test_a_409_naming_our_own_scope_does_not_wait(self, monkeypatch):
        # The regression's actual shape: GET raced or under-reported, the POST
        # came back 409, and the wait loop engaged on our own lock.
        monkeypatch.setattr(
            requests, 'get', lambda *a, **k: _FakeResp(200, {'locked': False}))
        monkeypatch.setattr(
            requests, 'post',
            lambda *a, **k: _FakeResp(409, {'lock': {'user': CI_HOLDER.format(4242)}}))
        self._no_sleep(monkeypatch)
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'MASTER', CI_HOLDER.format(9999), wait_seconds=1800)
        assert state == 'already_ours'

    def test_a_409_from_a_genuinely_different_job_still_waits_then_fails(self, monkeypatch):
        # The guarantee that must survive: a foreign holder is still a conflict.
        monkeypatch.setattr(
            requests, 'get', lambda *a, **k: _FakeResp(200, {'locked': False}))
        other = 'ci:github:lagerdata/lager#32408637976-1/unit-tests@MASTER:1'
        monkeypatch.setattr(
            requests, 'post',
            lambda *a, **k: _FakeResp(409, {'lock': {'user': other}}))
        with pytest.raises(SystemExit) as exc:
            box_storage.acquire_box_lock(
                '10.0.0.1', 'MASTER', CI_HOLDER.format(9999), wait_seconds=0)
        assert exc.value.code == 6  # exit_codes.LOCKED

    def test_a_dev_users_own_lock_still_works(self, monkeypatch):
        monkeypatch.setattr(
            requests, 'get',
            lambda *a, **k: _FakeResp(200, {'locked': True, 'user': 'alice'}))
        self._no_post(monkeypatch)
        state, _ = box_storage.acquire_box_lock(
            '10.0.0.1', 'lab-box', 'alice', wait_seconds=0)
        assert state == 'already_ours'


# ---------------------------------------------------------------------------
# Release retry (#645). `lager install` and `lager update` restart the
# container serving the lock API, and their single release POST raced it
# coming back. A lost release left the box locked for the whole lock TTL
# (an hour for an install), and nothing said so.
# ---------------------------------------------------------------------------


class _FakeClock:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _scripted_post(monkeypatch, outcomes):
    """requests.post returns (or raises) each outcome in turn; records calls."""
    calls = []
    remaining = list(outcomes)

    def fake_post(*a, **k):
        calls.append(a)
        outcome = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(requests, 'post', fake_post)
    return calls


class TestReleaseBoxLockRetry:
    def test_no_retry_by_default(self, monkeypatch):
        calls = _scripted_post(monkeypatch, [requests.exceptions.ConnectionError('down')])
        assert box_storage.release_box_lock('10.0.0.1', 'alice') is False
        assert len(calls) == 1

    def test_retries_until_the_box_answers(self, monkeypatch):
        clock = _FakeClock()
        calls = _scripted_post(monkeypatch, [
            requests.exceptions.ConnectionError('down'),
            requests.exceptions.ConnectionError('still down'),
            _FakeResp(200),
        ])
        assert box_storage.release_box_lock(
            '10.0.0.1', 'alice', retry_seconds=90,
            _sleep=clock.sleep, _clock=clock.clock,
        ) is True
        assert len(calls) == 3

    def test_a_gateway_5xx_is_retried(self, monkeypatch):
        # A gateway answers 502 while lager behind it is still coming up.
        clock = _FakeClock()
        calls = _scripted_post(monkeypatch, [
            _FakeResp(502, {'error': 'upstream unavailable'}), _FakeResp(200),
        ])
        assert box_storage.release_box_lock(
            '10.0.0.1', 'alice', retry_seconds=90,
            _sleep=clock.sleep, _clock=clock.clock,
        ) is True
        assert len(calls) == 2

    def test_a_refusal_is_an_answer_and_is_not_retried(self, monkeypatch):
        clock = _FakeClock()
        calls = _scripted_post(monkeypatch, [_FakeResp(403, {'error': 'not yours'})])
        assert box_storage.release_box_lock(
            '10.0.0.1', 'alice', retry_seconds=90,
            _sleep=clock.sleep, _clock=clock.clock,
        ) is False
        assert len(calls) == 1
        assert clock.sleeps == []

    def test_gives_up_at_the_deadline_and_says_so(self, monkeypatch, capsys):
        clock = _FakeClock()
        _scripted_post(monkeypatch, [requests.exceptions.ConnectionError('down')])
        assert box_storage.release_box_lock(
            '10.0.0.1', 'alice', quiet=False, retry_seconds=90,
            _sleep=clock.sleep, _clock=clock.clock,
        ) is False
        assert 85 <= clock.now <= 95, clock.now
        err = capsys.readouterr().err
        assert 'retrying for up to' in err
        assert 'did not answer the lock release' in err


class TestAutoLockReleaseRetry:
    """The auto-lock variants pass the retry window through, and a release
    that still fails names the lock and the way to clear it."""

    def _patch(self, monkeypatch, release_result):
        seen = []
        monkeypatch.setattr(box_storage, 'acquire_box_lock', lambda *a, **k: ('acquired', {}))
        monkeypatch.setattr(
            box_storage, 'release_box_lock',
            lambda *a, **k: seen.append(k) or release_result,
        )
        monkeypatch.setattr(box_storage, 'get_lock_holder', lambda: 'test-holder')
        monkeypatch.setattr(
            box_storage, 'HeartbeatThread',
            lambda *a, **k: mock.Mock(start=mock.Mock(), stop=mock.Mock()),
        )
        return seen

    def test_with_variant_passes_the_window(self, monkeypatch):
        seen = self._patch(monkeypatch, True)
        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install', release_retry_seconds=90,
        ):
            pass
        assert seen == [{'quiet': False, 'retry_seconds': 90}]

    def test_with_variant_failed_release_says_how_to_clear(self, monkeypatch, capsys):
        self._patch(monkeypatch, False)
        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install', ttl_seconds=3600, release_retry_seconds=90,
        ):
            pass
        err = capsys.readouterr().err
        assert 'did not confirm the release' in err
        assert 'An unreleased lock stays held for up to 1h.' in err
        assert 'lager boxes unlock --box lab-box --force' in err

    def test_with_variant_default_stays_silent(self, monkeypatch, capsys):
        seen = self._patch(monkeypatch, False)
        with box_storage.auto_lock_around_command('10.0.0.1', 'lab-box', 'install-wheel'):
            pass
        assert seen == [{'quiet': True, 'retry_seconds': 0}]
        assert 'did not confirm the release' not in capsys.readouterr().err

    def test_imperative_variant_failed_release_says_how_to_clear(self, monkeypatch, capsys):
        seen = self._patch(monkeypatch, False)
        release = box_storage.auto_lock_acquire_for_command(
            '10.0.0.1', 'lab-box', 'update', release_retry_seconds=90,
        )
        release()
        assert seen == [{'quiet': False, 'retry_seconds': 90}]
        err = capsys.readouterr().err
        assert 'lager boxes unlock --box lab-box --force' in err

    def test_no_expiry_lock_says_so(self, monkeypatch, capsys):
        self._patch(monkeypatch, False)
        with box_storage.auto_lock_around_command(
            '10.0.0.1', 'lab-box', 'install',
            ttl_seconds=box_storage.NO_LOCK_EXPIRY, release_retry_seconds=90,
        ):
            pass
        assert 'stays held with no expiry' in capsys.readouterr().err


@pytest.mark.parametrize('relpath, call', [
    ('cli/commands/utility/install.py', 'auto_lock_around_command('),
    ('cli/commands/utility/update.py', 'auto_lock_acquire_for_command('),
])
def test_commands_that_restart_the_lock_server_retry_their_release(relpath, call):
    """install and update rebuild the container serving the lock API, so
    their release must be the retrying one."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    with open(os.path.join(root, relpath), encoding='utf-8') as fh:
        text = fh.read()
    start = text.index(call, text.index('import (') + 1)
    window = text[start:text.index(')', text.index('release_retry_seconds', start))]
    assert 'release_retry_seconds=RELEASE_RETRY_SECONDS' in window, relpath
