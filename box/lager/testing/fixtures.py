# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Net fixtures for pytest suites run with ``lager python --pytest``.

Two ways to get a net, both resolved from the box's saved nets::

    import pytest
    from lager.testing.fixtures import net_fixture

    vbat = net_fixture('vbat')                   # a fixture named vbat

    def test_rail(vbat):
        vbat.set_voltage(3.7)

    @pytest.mark.lager_net('uart0')
    def test_console(lager_net):                 # the marker names the net
        ...

A net that is not saved on this box skips the test: the suite is for some
other bench. A net whose role is not the one asked for is an error.

**Safe teardown.** When the test ends, a net that declares a ``safe_state``
(``lager nets set-safe-state``) is put into it, through the same box service
that restores every declared net when a ``lager python`` job ends. A net with
no ``safe_state`` is left as the test left it. A restore that fails ends the
test as an error, reported as a bench fault: the next test would otherwise
start from a bench in an unknown state.
"""

import os

import pytest

__all__ = ['net_fixture', 'resolve_net', 'restore_net']

# The box's net service, reached from inside the container (see
# lager.python.executor._request_safe_state_restore).
NET_SERVICE_URL = 'http://127.0.0.1:9000'
RESTORE_TIMEOUT_S = 30


def _saved_net(name):
    from lager.nets.net import Net
    for rec in Net.get_local_nets():
        if isinstance(rec, dict) and rec.get('name') == name:
            return rec
    return None


def resolve_net(name, role=None):
    """``(net, saved_record)`` for a saved net, skipping when it is absent."""
    from lager.nets.constants import NetType
    from lager.nets.net import Net

    rec = _saved_net(name)
    if rec is None:
        pytest.skip(f"net '{name}' is not saved on this box")
    saved_role = rec.get('role')
    if role is not None and saved_role != role:
        raise pytest.UsageError(
            f"net '{name}' is a {saved_role or 'net with no role'}, not a {role}")
    net_type = NetType.from_role(saved_role) if saved_role else None
    return Net.get(name, type=net_type), rec


def restore_net(name, *, post=None):
    """Put one net into its declared safe state now.

    Returns the box's restore report. ``post`` is for tests.

    Raises:
        LagerBackendError: the restore did not happen (a bench fault).
    """
    from lager.exceptions import LagerBackendError

    if post is None:
        import requests
        post = requests.post
    try:
        resp = post(f'{NET_SERVICE_URL}/bench/safe',
                    json={'reason': 'test-teardown',
                          'job': os.environ.get('LAGER_PROCESS_ID'),
                          'nets': [name]},
                    timeout=RESTORE_TIMEOUT_S)
        report = resp.json() if resp.status_code == 200 else None
    except Exception as exc:  # pylint: disable=broad-except
        raise LagerBackendError(f'could not reach the net service: {exc}',
                                device=name, backend='safe-state') from exc
    if not isinstance(report, dict):
        raise LagerBackendError(f'the net service answered HTTP {resp.status_code}',
                                device=name, backend='safe-state')
    if not report.get('ok'):
        errors = [f"{n.get('name')}: {n.get('error')}" for n in report.get('nets') or []
                  if not n.get('ok')]
        raise LagerBackendError(
            'not restored to its safe state' + (f" ({'; '.join(errors)})" if errors else ''),
            device=name, backend='safe-state')
    return report


def _provide(name, role=None):
    net, rec = resolve_net(name, role)
    yield net
    if rec.get('safe_state') is not None:
        restore_net(name)


def net_fixture(name, role=None, *, fixture_name=None):
    """A pytest fixture that yields the saved net ``name``.

    Assign it at module level in a test file or ``conftest.py``; the fixture
    is named after the net unless ``fixture_name`` says otherwise (use it when
    the net name is not a Python identifier). Function-scoped, so a net with
    a ``safe_state`` is restored after every test that used it.
    """
    @pytest.fixture(name=fixture_name or name.replace('-', '_'))
    def _fixture():
        yield from _provide(name, role)
    return _fixture


@pytest.fixture
def lager_net(request):
    """The net named by ``@pytest.mark.lager_net(name, role=None)``."""
    marker = request.node.get_closest_marker('lager_net')
    if marker is None or not marker.args:
        raise pytest.UsageError('lager_net needs @pytest.mark.lager_net("<net name>")')
    yield from _provide(marker.args[0], marker.kwargs.get('role'))
