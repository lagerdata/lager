# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""cli/update_check.py: the once-a-day PyPI check and its notice.

Covers the version comparison, the cache freshness rule, the fallback to the
cached version when PyPI cannot be reached, and the once-a-day limit on the
notice itself. No network: the PyPI fetch is replaced per test.
"""

import json
import threading
import time

import pytest

from cli import update_check


@pytest.fixture
def cache_file(tmp_path, monkeypatch):
    path = tmp_path / 'lager_update_check'
    monkeypatch.setattr(update_check, 'CACHE_FILE', str(path))
    return path


def _write(path, **fields):
    path.write_text(json.dumps(fields))


def _no_fetch():
    raise AssertionError('PyPI was fetched although the cache is fresh')


class _Done:
    """A finished thread stand-in, for notify_if_update_available."""
    def join(self, timeout=None):
        pass


# --------------------------------------------------------------------------- #
# Version comparison                                                          #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize('newer, older', [
    ('1.10.0', '1.9.0'),    # a string compare gets this one wrong
    ('2.0.0', '1.99.99'),
    ('1.2.10', '1.2.9'),
    ('1.2.1', '1.2'),
])
def test_versions_compare_numerically(newer, older):
    assert update_check._parse_version(newer) > update_check._parse_version(older)


def test_surrounding_whitespace_is_ignored():
    assert update_check._parse_version(' 1.2.3\n') == (1, 2, 3)


@pytest.mark.parametrize('bad', ['', 'abc', None, 7])
def test_an_unparseable_version_is_the_lowest(bad):
    assert update_check._parse_version(bad) == (0,)


# --------------------------------------------------------------------------- #
# Cache freshness                                                             #
# --------------------------------------------------------------------------- #

def test_no_cache_means_check(cache_file):
    assert update_check._should_check() is True


def test_a_fresh_cache_means_no_check(cache_file):
    _write(cache_file, latest_version='1.0.0', checked_at=time.time() - 60)
    assert update_check._should_check() is False


def test_a_day_old_cache_means_check(cache_file):
    _write(cache_file, latest_version='1.0.0',
           checked_at=time.time() - update_check.CHECK_INTERVAL_SECONDS - 60)
    assert update_check._should_check() is True


@pytest.mark.parametrize('content', ['not json', '{}', '{"checked_at": "x"}'])
def test_a_broken_cache_means_check(cache_file, content):
    cache_file.write_text(content)
    assert update_check._should_check() is True


# --------------------------------------------------------------------------- #
# The background worker                                                       #
# --------------------------------------------------------------------------- #

def test_a_fresh_cache_answers_without_a_fetch(cache_file, monkeypatch):
    _write(cache_file, latest_version='3.1.0', checked_at=time.time() - 60)
    monkeypatch.setattr(update_check, '_fetch_latest_version', _no_fetch)
    result = {}
    update_check._run_check(result)
    assert result == {'latest_version': '3.1.0'}


def test_a_stale_cache_is_refreshed_from_pypi(cache_file, monkeypatch):
    old = time.time() - update_check.CHECK_INTERVAL_SECONDS - 60
    _write(cache_file, latest_version='3.1.0', checked_at=old, notified_at=old)
    monkeypatch.setattr(update_check, '_fetch_latest_version', lambda: '3.2.0')
    result = {}
    update_check._run_check(result)
    assert result == {'latest_version': '3.2.0'}
    stored = json.loads(cache_file.read_text())
    assert stored['latest_version'] == '3.2.0'
    assert stored['checked_at'] > old
    # A refresh keeps the record of when the notice was last shown.
    assert stored['notified_at'] == old


def test_pypi_unreachable_falls_back_to_the_cached_version(cache_file, monkeypatch):
    old = time.time() - update_check.CHECK_INTERVAL_SECONDS - 60
    _write(cache_file, latest_version='3.1.0', checked_at=old)
    monkeypatch.setattr(update_check, '_fetch_latest_version', lambda: None)
    result = {}
    update_check._run_check(result)
    assert result == {'latest_version': '3.1.0'}
    # Nothing was learned, so the cache still says it needs a check.
    assert json.loads(cache_file.read_text())['checked_at'] == old


def test_pypi_unreachable_and_no_cache_reports_nothing(cache_file, monkeypatch):
    monkeypatch.setattr(update_check, '_fetch_latest_version', lambda: None)
    result = {}
    update_check._run_check(result)
    assert result == {'latest_version': None}
    assert not cache_file.exists()


def test_start_background_check_fills_the_holder(cache_file, monkeypatch):
    monkeypatch.setattr(update_check, '_fetch_latest_version', lambda: '9.9.9')
    thread, result = update_check.start_background_check()
    assert isinstance(thread, threading.Thread) and thread.daemon
    thread.join(timeout=5)
    assert result == {'latest_version': '9.9.9'}


# --------------------------------------------------------------------------- #
# The notice                                                                  #
# --------------------------------------------------------------------------- #

def test_a_newer_release_is_announced_once(cache_file, capsys):
    update_check.notify_if_update_available(
        '1.9.0', _Done(), {'latest_version': '1.10.0'})
    err = capsys.readouterr().err
    assert '1.9.0' in err and '1.10.0' in err
    assert 'pip install --upgrade lager-cli' in err
    assert 'notified_at' in json.loads(cache_file.read_text())

    # The same day, a second command says nothing.
    update_check.notify_if_update_available(
        '1.9.0', _Done(), {'latest_version': '1.10.0'})
    assert capsys.readouterr().err == ''


def test_a_notice_older_than_a_day_is_shown_again(cache_file, capsys):
    _write(cache_file, latest_version='1.10.0', checked_at=time.time(),
           notified_at=time.time() - update_check.CHECK_INTERVAL_SECONDS - 60)
    update_check.notify_if_update_available(
        '1.9.0', _Done(), {'latest_version': '1.10.0'})
    assert 'Update available' in capsys.readouterr().err


@pytest.mark.parametrize('current, latest', [
    ('1.10.0', '1.10.0'),   # up to date
    ('1.10.0', '1.9.0'),    # ahead of PyPI, as a source checkout can be
])
def test_no_notice_unless_pypi_is_newer(cache_file, capsys, current, latest):
    update_check.notify_if_update_available(
        current, _Done(), {'latest_version': latest})
    assert capsys.readouterr() == ('', '')
    assert not cache_file.exists()


def test_no_notice_when_the_check_found_nothing(cache_file, capsys):
    update_check.notify_if_update_available('1.0.0', _Done(), {})
    update_check.notify_if_update_available(
        '1.0.0', _Done(), {'latest_version': None})
    assert capsys.readouterr() == ('', '')
