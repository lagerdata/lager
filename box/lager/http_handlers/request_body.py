# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Shared parsing of a JSON request body for the port-9000 Flask routes.

``request.get_json()`` raises BadRequest on a malformed body, and
``request.get_json() or {}`` lets a JSON list, string or number through to
``data.get(...)``. Both ended in a route's catch-all and were answered 500.
They are client errors, so every route that reads a JSON object body parses
it here and answers 400 with one of the messages below.
"""

from __future__ import annotations

import json
import math

from flask import request

NOT_JSON = 'Request body is not valid JSON'
NOT_OBJECT = 'Request body must be a JSON object'
PARAMS_NOT_OBJECT = 'params must be a JSON object'


def json_object_body():
    """The request body as a dict, or the reason it is refused.

    Returns ``(data, error)``. On success ``error`` is None; on failure
    ``data`` is None and ``error`` is the message for a 400 reply. An empty
    body means ``{}``, as it always has.
    """
    data = request.get_json(silent=True)
    if data is None:
        raw = request.get_data()
        if not raw.strip():
            return {}, None
        # get_json(silent=True) gives None both for a malformed body and for
        # a literal ``null``; only the second is valid JSON.
        if request.is_json:
            try:
                json.loads(raw)
            except ValueError:
                return None, NOT_JSON
            return None, NOT_OBJECT
        return None, NOT_JSON
    if not isinstance(data, dict):
        return None, NOT_OBJECT
    return data, None


def params_object(data, key='params'):
    """``data[key]`` as a dict (missing or null means ``{}``), or the refusal.

    Returns ``(params, error)`` like :func:`json_object_body`.
    """
    params = data.get(key)
    if params is None:
        return {}, None
    if not isinstance(params, dict):
        return None, PARAMS_NOT_OBJECT
    return params, None


MONITOR_INTERVAL_DEFAULT = 1.0
MONITOR_INTERVAL_MIN = 0.1
MONITOR_INTERVAL_MAX = 3600.0


def monitor_interval(value):
    """A monitor's poll interval in seconds, from a client-supplied value.

    Missing, non-numeric and non-finite values mean the default; anything
    else is clamped to ``[MONITOR_INTERVAL_MIN, MONITOR_INTERVAL_MAX]``. The
    interval ends up in ``threading.Event.wait``, which raises OverflowError
    for ``inf`` or a huge number -- outside the monitor loop's error handling,
    so the thread died and the session stopped updating with no error sent.
    """
    try:
        interval = float(MONITOR_INTERVAL_DEFAULT if value is None else value)
    except (TypeError, ValueError):
        return MONITOR_INTERVAL_DEFAULT
    if not math.isfinite(interval):
        return MONITOR_INTERVAL_DEFAULT
    return max(MONITOR_INTERVAL_MIN, min(interval, MONITOR_INTERVAL_MAX))
