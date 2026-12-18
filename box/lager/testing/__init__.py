# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.testing - measurements, checks and per-test results for bench tests.

Two functions work in any script, under pytest or not::

    from lager.testing import measure, check

    v = supply.voltage()
    measure('vout', v, lo=3.2, hi=3.4, unit='V')
    check(dut.boot_banner_seen(), 'DUT printed its boot banner')

Each call returns whether it passed and, under ``lager python``, lands in the
run record: in that test's ``results[]`` entry under ``lager python --pytest``,
or in one entry named after the script otherwise.

Under pytest (``lager python tests/ --pytest``), a failed ``measure`` or
``check`` also fails the test, after the test body has finished, so one bad
reading does not hide the readings after it. Outside pytest they only record:
a plain script decides for itself what a failed measurement means, and its
exit code stays the verdict.

Outside ``lager python`` (``LAGER_RUN_RESULTS`` unset) nothing is written and
both functions still return their verdict, so a test runs anywhere.

The pytest plugin is :mod:`lager.testing.plugin`. ``lager python --pytest``
loads it; to load it in a pytest run of your own, pass
``-p lager.testing.plugin``.
"""

import json
import math
import os
import re
from typing import Any, Dict

__all__ = ['measure', 'check', 'LagerTestTimeout', 'RESULTS_ENV']

RESULTS_ENV = 'LAGER_RUN_RESULTS'

_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z')
_MAX_UNIT_LEN = 32
_MAX_MESSAGE_LEN = 4096
# Numbers a run record can hold exactly (see lager.run_assertions).
_MAX_EXACT_INT = 2 ** 53 - 1


class LagerTestTimeout(Exception):
    """A test ran past its per-test timeout (``lager_timeout``)."""


# The test the plugin is running now, and what failed in it. Module state,
# because measure() and check() are called from test code that has no handle
# on the plugin. None outside pytest.
_state: Dict[str, Any] = {'nodeid': None, 'failures': None}


def _set_current(nodeid):
    """Called by the plugin around each test."""
    _state['nodeid'] = nodeid
    _state['failures'] = [] if nodeid is not None else None


def _take_failures():
    failures = _state['failures'] or []
    if _state['failures'] is not None:
        _state['failures'] = []
    return failures


def _number(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{what} must be a number, not {type(value).__name__}')
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError(f'{what} must be finite')
    if isinstance(value, int) and abs(value) > _MAX_EXACT_INT:
        raise ValueError(f'{what} {value} is too large to record exactly')
    return value


def _emit(line):
    """Append one JSON line to the run's results file, if there is one."""
    path = os.environ.get(RESULTS_ENV)
    if not path:
        return False
    line = dict(line)
    line['nodeid'] = _state['nodeid']
    with open(path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(line, ensure_ascii=False) + '\n')
    return True


def measure(name, value, lo=None, hi=None, unit=None):
    """Record a measured value against its limits.

    Args:
        name: 1-128 characters of letters, digits and ``. _ : / -``,
            starting with a letter or digit.
        value: the reading, a finite number.
        lo, hi: inclusive limits; None means no limit on that side.
        unit: an optional unit label, such as ``V`` or ``mA``.

    Returns:
        bool: True when ``lo <= value <= hi``.

    Raises:
        ValueError: the name, value, limits or unit cannot be recorded.
    """
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(f'invalid measurement name {name!r}')
    _number(value, 'value')
    if lo is not None:
        _number(lo, 'lo')
    if hi is not None:
        _number(hi, 'hi')
    if lo is not None and hi is not None and lo > hi:
        raise ValueError(f'lo ({lo}) is greater than hi ({hi})')
    if unit is not None and (not isinstance(unit, str) or len(unit) > _MAX_UNIT_LEN):
        raise ValueError(f'unit must be a string of at most {_MAX_UNIT_LEN} characters')

    ok = (lo is None or value >= lo) and (hi is None or value <= hi)
    _emit({'kind': 'measurement', 'name': name, 'value': value,
           'lo': lo, 'hi': hi, 'unit': unit, 'ok': ok})
    if not ok and _state['failures'] is not None:
        limits = f"[{'-inf' if lo is None else lo}, {'inf' if hi is None else hi}]"
        _state['failures'].append(
            f"measurement '{name}' = {value}{' ' + unit if unit else ''} is outside {limits}")
    return ok


def check(condition, message=''):
    """Record a pass/fail check.

    Returns:
        bool: ``bool(condition)``.
    """
    if not isinstance(message, str):
        message = str(message)
    message = message[:_MAX_MESSAGE_LEN]
    ok = bool(condition)
    _emit({'kind': 'check', 'message': message, 'ok': ok})
    if not ok and _state['failures'] is not None:
        _state['failures'].append(f'check failed: {message}' if message else 'check failed')
    return ok
