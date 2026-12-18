# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Per-net safe state: what the bench is put back to when a job ends.

A saved net may declare ``"safe_state"``: the condition its instrument should
be left in whenever no ``lager python`` job is driving it. The box applies
every declared safe state after each job, however the job ended -- normal
exit, uncaught exception, ``--timeout``, ``--kill``, or a client that went
away mid-run -- and on demand through ``POST /bench/safe`` (``lager bench
safe``).

Why the box does this and not the script: a script's ``finally`` is the right
place for teardown, but it is not guaranteed to run. A script that is
SIGKILLed after ignoring its interrupt, one wedged in an uninterruptible
instrument read, or one whose author never wrote a ``finally`` all leave rails
live. The box runs after the script's whole process tree is gone, so it has
nothing to wait for and nobody to be cut short by.

The feature is opt-in. A net with no ``safe_state`` key is never touched, and a
box on which no net declares one behaves exactly as it did before this module
existed.

The box cannot see which nets a script touched -- hardware calls happen
in-process inside the script -- so a restore applies every declared net. That
is also why the job-end restore is skipped while another job is still running
(see ``lager.python.executor``): restoring under a live job would cut power out
from under it.

USB hub ports are deliberately excluded. A port may power one of the box's own
instruments or the DUT's debug probe, and toggling it as a side effect of a
job ending is never what anyone meant.

This module is import-light on purpose: the python-execution service imports
it to decide whether a restore is needed at all, and must not pull in Flask or
any driver to do so. The role executors that actually drive instruments are
imported lazily, inside the :9000 process that serves ``POST /bench/safe``.
"""

import datetime
import json
import logging
import threading
import time

logger = logging.getLogger(__name__)

SAVED_NETS_PATH = '/etc/lager/saved_nets.json'

# The closed table of what each role may declare. A role that is not here
# cannot have a safe state; a value that is not listed for its role is
# refused when it is set, so nothing unenforceable is ever stored.
ALLOWED = {
    'power-supply': ('off',),
    'battery': ('off',),
    'solar': ('off',),
    'eload': ('off',),
    'dac': ('zero',),
    'gpio': ('low', 'high'),
}

# Roles refused by name, with a reason, rather than by absence from ALLOWED.
NEVER = {
    'usb': ('USB hub ports are never changed by a safe-state restore: a port '
            'may power one of the box\'s own instruments or the debug probe'),
}

# Order in which roles are restored. Power first, then loads, then signal
# outputs: driving a gpio high or a DAC into a DUT whose rail is still up is
# harmless, but leaving a signal driven into a DUT that has just lost power
# can back-power it through its I/O pins. Restoring power before signals means
# the DUT is unpowered by the time any signal is touched.
RESTORE_ORDER = ('power-supply', 'battery', 'solar', 'eload', 'dac', 'gpio')

# How long one net's restore may take before it is reported as failed and the
# next net is started. The instrument call itself is not cancelled -- it goes
# through hardware_service, which has its own operation timeouts -- but the
# restore no longer waits for it.
PER_NET_TIMEOUT_S = 5.0

# The whole restore's budget. Nets not started by then are reported as not
# attempted. lager.python.executor folds this into QUIESCE_WAIT_S, so the
# next job's wait always covers a restore that uses all of it.
RESTORE_MAX_S = 20.0


def allowed_roles_text():
    return ', '.join(f'{role} ({"|".join(values)})' for role, values in ALLOWED.items())


def validate(role, value):
    """Check a safe state against a net's role.

    Returns ``(normalized, error)``. ``normalized`` is None with no error when
    ``value`` is None, which means "clear".
    """
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, 'safe_state must be a string or null'
    normalized = value.strip().lower()
    if role in NEVER:
        return None, NEVER[role]
    if role not in ALLOWED:
        return None, (f"a {role or 'net without a role'} net cannot have a safe state; "
                      f'roles that can: {allowed_roles_text()}')
    if normalized not in ALLOWED[role]:
        return None, (f"'{value}' is not a safe state for a {role} net; "
                      f"use {' or '.join(ALLOWED[role])}")
    return normalized, None


def load_saved_nets(path=None):
    """The saved nets, read straight from disk. [] when absent or unreadable.

    Deliberately not ``Net.get_local_nets``: the python service calls this on
    every job and must not import the net stack to do it.
    """
    path = path or SAVED_NETS_PATH
    try:
        with open(path, 'r') as f:
            nets = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning('safe state: could not read %s: %s', path, exc)
        return []
    return nets if isinstance(nets, list) else []


def plan(nets):
    """The restore steps for ``nets``, in restore order.

    Pure. Each step is ``{"name", "role", "target"}``, ``target`` being the
    safe state to apply. Records whose
    declared value is not valid for their role (a file edited by hand, or a
    role changed after the value was set) are skipped with a warning rather
    than guessed at.
    """
    steps = []
    for rec in nets or ():
        if not isinstance(rec, dict) or rec.get('safe_state') is None:
            continue
        role = rec.get('role')
        value, error = validate(role, rec.get('safe_state'))
        if error or value is None:
            logger.warning("safe state: ignoring net '%s': %s", rec.get('name'), error)
            continue
        steps.append({'name': rec.get('name'), 'role': role, 'target': value})
    rank = {role: i for i, role in enumerate(RESTORE_ORDER)}
    steps.sort(key=lambda s: rank.get(s['role'], len(rank)))
    return steps


def any_declared(nets=None):
    """Whether any saved net declares a valid safe state."""
    return bool(plan(load_saved_nets() if nets is None else nets))


# ---------------------------------------------------------------------------
# Executors: how one step is carried out. Lazily imported, :9000 only.
# ---------------------------------------------------------------------------

def _supply_off(name):
    from lager.http_handlers.supply import _resolve_supply_proxy
    supply, _channel, _limits = _resolve_supply_proxy(name)
    supply.disable()


def _battery_off(name):
    from lager.http_handlers.battery import _resolve_battery_proxy
    battery, _channel = _resolve_battery_proxy(name)
    battery.disable()


def _net_command(role, action, params=None):
    def run(name):
        from lager.http_handlers.net_command import ROLE_ACTIONS
        ROLE_ACTIONS[role](name, role, action, dict(params or {}))
    return run


# (role, safe_state) -> callable(net_name). Each goes through the same code
# path the matching :9000 route uses, so hardware_service stays the only owner
# of each instrument's session.
DEFAULT_EXECUTORS = {
    ('power-supply', 'off'): _supply_off,
    ('battery', 'off'): _battery_off,
    ('solar', 'off'): _net_command('solar', 'stop'),
    ('eload', 'off'): _net_command('eload', 'disable'),
    ('dac', 'zero'): _net_command('dac', 'set', {'value': 0}),
    ('gpio', 'low'): _net_command('gpio', 'output_low'),
    ('gpio', 'high'): _net_command('gpio', 'output_high'),
}


def _run_with_timeout(fn, name, timeout_s):
    """Run ``fn(name)`` on a daemon thread. Returns an error string or None."""
    outcome = {}

    def target():
        try:
            fn(name)
            outcome['ok'] = True
        except BaseException as exc:  # pylint: disable=broad-except
            outcome['error'] = f'{type(exc).__name__}: {exc}'

    t = threading.Thread(target=target, name=f'safe-state-{name}', daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        return f'did not finish within {timeout_s:g}s'
    if 'error' in outcome:
        return outcome['error']
    return None


def apply(nets=None, *, reason, job=None, executors=None,
          per_net_timeout_s=None, budget_s=None):
    """Put every net that declares a safe state into it.

    Never raises. One net failing never stops the others.

    Args:
        nets: saved-net records; read from disk when None.
        reason: why, for the report and the log (``job-end``, ``cli``).
        job: the job id this restore follows, if any.
        executors: ``(role, value) -> callable(name)``; DEFAULT_EXECUTORS
            when None. Tests pass their own.
        per_net_timeout_s, budget_s: see PER_NET_TIMEOUT_S, RESTORE_MAX_S.

    Returns:
        dict: the report. ``ok`` is true when every planned net was restored
        (and vacuously when none declares a safe state).
    """
    if per_net_timeout_s is None:
        per_net_timeout_s = PER_NET_TIMEOUT_S
    if budget_s is None:
        budget_s = RESTORE_MAX_S
    executors = DEFAULT_EXECUTORS if executors is None else executors

    started_wall = time.time()
    started = time.monotonic()
    deadline = started + budget_s
    results = []
    try:
        steps = plan(load_saved_nets() if nets is None else nets)
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception('safe state: could not plan the restore')
        return _report(reason, job, started_wall, started, [], ok=False,
                       error=f'could not plan the restore: {exc}')

    for step in steps:
        entry: dict = {**step, 'ok': False, 'error': None}
        results.append(entry)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            entry['error'] = f'not attempted: the restore budget of {budget_s:g}s ran out'
            continue
        fn = executors.get((step['role'], step['target']))
        if fn is None:
            entry['error'] = 'no way to apply this safe state on this box'
            continue
        refused = _policy_refusal(step)
        if refused:
            entry['error'] = refused
            continue
        error = _run_with_timeout(fn, step['name'], min(per_net_timeout_s, remaining))
        if error:
            entry['error'] = error
        else:
            entry['ok'] = True

    ok = all(r['ok'] for r in results)
    report = _report(reason, job, started_wall, started, results, ok=ok)
    for r in results:
        if r['ok']:
            logger.info("safe state: net '%s' (%s) -> %s", r['name'], r['role'], r['target'])
        else:
            logger.error("safe state: net '%s' (%s) NOT restored to %s: %s",
                         r['name'], r['role'], r['target'], r['error'])
    return report


#: The bench-policy action each safe state performs (``lager.policy``).
#: Turning an output off is ``disable``, which every mode allows except on a
#: protected net; driving a level is ``write``.
_POLICY_ACTIONS = {'off': 'disable', 'zero': 'write', 'low': 'write', 'high': 'write'}


def _policy_refusal(step):
    """Why the bench policy refuses this restore step, or None.

    A safe state is saved in the nets file, which any script can write, so a
    restore is checked like any other caller's action: a script must not get
    a net driven at job end that the policy would refuse it directly. A
    protected net is never restored. Never raises: an unreadable policy is
    the policy module's to report, as ``policy_invalid``.
    """
    try:
        from lager import policy
        policy.check(step['name'], _POLICY_ACTIONS.get(step['target'], 'write'))
    except Exception as exc:  # pylint: disable=broad-except
        as_dict = getattr(exc, 'as_dict', None)
        body = as_dict() if callable(as_dict) else {}
        rule = body.get('rule') if isinstance(body, dict) else None
        if rule:
            return f'refused by the bench policy ({rule})'
        logger.exception("safe state: could not check net '%s' against the bench policy",
                         step['name'])
        return 'could not check the bench policy; see the box log'
    return None


def _report(reason, job, started_wall, started, nets, ok, error=None, skipped=None):
    return {
        'ok': ok,
        'reason': reason,
        'job': job,
        'startedAt': datetime.datetime.fromtimestamp(
            started_wall, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
        'durationS': round(time.monotonic() - started, 3),
        'nets': nets,
        'skipped': skipped,
        'error': error,
    }


def skipped_report(reason, job, why):
    """A report for a restore that was deliberately not run."""
    now = time.monotonic()
    return _report(reason, job, time.time(), now, [], ok=True, skipped=why)


def error_report(reason, job, error):
    """A report for a restore that could not be run at all."""
    now = time.monotonic()
    return _report(reason, job, time.time(), now, [], ok=False, error=error)


def failure_lines(report):
    """One human line per net that was not restored. [] when all were."""
    if not report:
        return []
    lines = []
    if report.get('error'):
        lines.append(f'lager python: safe state not restored: {report["error"]}')
    for r in report.get('nets') or ():
        if not r.get('ok'):
            lines.append(
                f"lager python: safe state not restored on {r.get('name')} "
                f"({r.get('role')} -> {r.get('target')}): {r.get('error')}")
    return lines

