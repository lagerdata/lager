# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
The pytest plugin behind ``lager python --pytest``.

Loaded explicitly (``-p lager.testing.plugin``), never by entry point, so a
pytest run on the box that did not ask for it is unaffected. It adds:

* **Per-test results.** One line per test goes to the run's results file
  (``LAGER_RUN_RESULTS``), which the box turns into the run record's
  ``results[]``: outcome, duration, the failure message, and every
  :func:`lager.testing.measure` / :func:`~lager.testing.check` the test made.
* **Bench faults kept apart.** A test that failed because an instrument or
  probe failed (:func:`lager.is_bench_fault`) is recorded with
  ``errorKind: bench``, and the run exits 12 (``bench_fault``) rather than 1.
* **Per-test timeouts.** ``@pytest.mark.lager_timeout(seconds)`` or
  ``--lager-test-timeout SECONDS`` bounds a test's setup and body. The test
  is interrupted with :class:`~lager.testing.LagerTestTimeout`, so its
  fixtures, and the safe teardown of its nets, still run. Teardown itself is
  never interrupted.
* **Net fixtures.** ``lager_net`` and the markers in
  :mod:`lager.testing.fixtures`.
* **Exit codes that do not collide with lager's.** pytest's own 2-5
  (interrupted, internal error, usage error, no tests) become 1; the cause is
  in the record. All passed = 0, any bench fault = 12, other failures = 1.
"""

import signal
import threading
import time

import pytest

from lager import testing
from lager.testing.fixtures import lager_net  # noqa: F401  (registers the fixture)

BENCH_FAULT_EXIT = 12

_PYTEST_EXIT_REASONS = {
    2: 'interrupted',
    3: 'pytest internal error',
    4: 'pytest usage error',
    5: 'no tests collected',
}

_MAX_MESSAGE_LEN = 4096


def pytest_addoption(parser):
    group = parser.getgroup('lager')
    group.addoption('--lager-test-timeout', type=float, default=0.0, metavar='SECONDS',
                    help='Fail any test whose setup and body take longer than this (0 = no limit). '
                         '@pytest.mark.lager_timeout(seconds) overrides it per test.')


def pytest_configure(config):
    config.addinivalue_line(
        'markers', 'lager_timeout(seconds): fail the test if its setup and body run longer')
    config.addinivalue_line(
        'markers', 'lager_net(name, role=None): the saved net the lager_net fixture yields')
    config._lager_results = {}  # nodeid -> entry being built  # pylint: disable=protected-access
    config._lager_bench = False  # pylint: disable=protected-access


# --------------------------------------------------------------- timeouts ---

def _timeout_for(item):
    marker = item.get_closest_marker('lager_timeout')
    if marker is not None and marker.args:
        return float(marker.args[0])
    return float(item.config.getoption('--lager-test-timeout') or 0)


def _can_alarm():
    return hasattr(signal, 'SIGALRM') and threading.current_thread() is threading.main_thread()


class _Deadline:
    """Arms SIGALRM for what is left of a test's budget, phase by phase."""

    def __init__(self, item):
        self.seconds = _timeout_for(item)
        self.deadline = time.monotonic() + self.seconds if self.seconds > 0 else None
        self.previous = None

    def arm(self):
        if self.deadline is None or not _can_alarm():
            return
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise testing.LagerTestTimeout(f'test exceeded its {self.seconds:g}s timeout')

        def on_alarm(_signum, _frame):
            raise testing.LagerTestTimeout(f'test exceeded its {self.seconds:g}s timeout')

        self.previous = signal.signal(signal.SIGALRM, on_alarm)
        signal.setitimer(signal.ITIMER_REAL, remaining)

    def disarm(self):
        if self.deadline is None or not _can_alarm():
            return
        signal.setitimer(signal.ITIMER_REAL, 0)
        if self.previous is not None:
            signal.signal(signal.SIGALRM, self.previous)
            self.previous = None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):  # pylint: disable=unused-argument
    item._lager_deadline = _Deadline(item)  # pylint: disable=protected-access
    testing._set_current(item.nodeid)  # pylint: disable=protected-access
    try:
        return (yield)
    finally:
        testing._set_current(None)  # pylint: disable=protected-access


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    deadline = item._lager_deadline  # pylint: disable=protected-access
    deadline.arm()
    try:
        return (yield)
    finally:
        deadline.disarm()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    deadline = item._lager_deadline  # pylint: disable=protected-access
    deadline.arm()
    try:
        result = yield
    finally:
        deadline.disarm()
    # Soft assertions: every failed measure()/check() in the body, reported
    # together once the body has run to its end.
    failures = testing._take_failures()  # pylint: disable=protected-access
    if failures:
        raise AssertionError('\n'.join(failures))
    return result


# ---------------------------------------------------------------- results ---

def _error_kind(excinfo):
    if excinfo is None:
        return None
    exc = excinfo.value
    if isinstance(exc, testing.LagerTestTimeout):
        return 'timeout'
    from lager import is_bench_fault
    if is_bench_fault(exc):
        return 'bench'
    if isinstance(exc, (AssertionError, pytest.fail.Exception)):
        return 'assertion'
    return 'exception'


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):  # pylint: disable=unused-argument
    report = yield
    if report.failed:
        report.lager_error_kind = _error_kind(call.excinfo)
    return report


def _message(report):
    if report.skipped and isinstance(report.longrepr, tuple) and len(report.longrepr) == 3:
        text = str(report.longrepr[2])
    else:
        text = report.longreprtext or ''
    if hasattr(report, 'wasxfail') and not text:
        text = report.wasxfail or ''
    return text[-_MAX_MESSAGE_LEN:] if text else None


def _merge(entry, report):
    """Fold one phase's report into the test's entry, the way JUnit does."""
    entry['durationS'] = round(entry['durationS'] + (report.duration or 0.0), 6)
    xfail = hasattr(report, 'wasxfail')
    if report.when == 'call':
        if report.passed:
            entry['outcome'] = 'xpassed' if xfail else 'passed'
        elif report.skipped:
            entry['outcome'] = 'xfailed' if xfail else 'skipped'
        else:
            entry['outcome'] = 'failed'
    elif report.skipped:
        if entry['outcome'] is None:
            entry['outcome'] = 'skipped'
    elif report.failed:
        # A failed setup or teardown is an error, and outranks the body's
        # verdict: the test did not run, or left the bench in a bad state.
        entry['outcome'] = 'error'
    if report.failed or report.skipped:
        message = _message(report)
        if message and entry['message'] is None:
            entry['message'] = message
    kind = getattr(report, 'lager_error_kind', None)
    if kind and (entry['errorKind'] is None or kind == 'bench'):
        entry['errorKind'] = kind


def pytest_runtest_logreport(report):
    config = _config_of(report)
    if config is None:
        return
    entries = config._lager_results  # pylint: disable=protected-access
    entry = entries.setdefault(report.nodeid, {
        'outcome': None, 'errorKind': None, 'durationS': 0.0, 'message': None,
    })
    _merge(entry, report)
    if report.when != 'teardown':
        return
    del entries[report.nodeid]
    if entry['outcome'] is None:
        entry['outcome'] = 'passed'
    if entry['errorKind'] == 'bench':
        config._lager_bench = True  # pylint: disable=protected-access
    if entry['outcome'] in ('passed', 'skipped', 'xfailed', 'xpassed'):
        entry['errorKind'] = None
    # Written with the test's own nodeid; measurements it made already carry it.
    testing._state['nodeid'] = report.nodeid  # pylint: disable=protected-access
    testing._emit({'kind': 'result', **entry})  # pylint: disable=protected-access


_CONFIG = {'config': None}


def _config_of(_report):
    return _CONFIG['config']


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    _CONFIG['config'] = session.config


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    status = int(exitstatus)
    bench = session.config._lager_bench  # pylint: disable=protected-access
    if bench:
        mapped = BENCH_FAULT_EXIT
    elif status == 0:
        mapped = 0
    else:
        mapped = 1
    testing._state['nodeid'] = None  # pylint: disable=protected-access
    testing._emit({'kind': 'session', 'pytestExitStatus': status,  # pylint: disable=protected-access
                   'reason': _PYTEST_EXIT_REASONS.get(status)})
    session.exitstatus = mapped
    _CONFIG['config'] = None
