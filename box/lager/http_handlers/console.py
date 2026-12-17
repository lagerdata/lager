# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Console capture endpoints on :9000 (``lager console``, ``UARTNet.console``).

    GET    /console                      the running captures
    GET    /console/<net>                read lines (starts the capture)
    POST   /console/<net>/write          write, under the write lease
    POST   /console/<net>/pause          close the port until resumed
    POST   /console/<net>/resume         release a pause lease
    DELETE /console/<net>                stop the capture

A read is a long poll, not a stream: it returns one JSON object when the
``until`` pattern matches, ``max_lines`` is reached, or ``wait`` seconds pass,
whichever is first. The client passes ``next_cursor`` back as ``since`` to
continue exactly where it stopped.
"""

from __future__ import annotations

import logging
import re

from flask import Flask, jsonify, request

from lager.console import registry
from lager.console.capture import ConsoleNotRunning, WriteInUse

from .request_body import json_object_body

logger = logging.getLogger(__name__)

#: Longest single long poll. A client wanting longer polls again.
MAX_WAIT_S = 60.0
#: Most lines one reply carries.
MAX_LINES_CAP = 20000


# Every error reply below is built from values the handler already holds (the
# net name, the parameter name, the capture state, the lease holder), never
# from an exception's text: an exception's message can carry paths, device
# details or library internals. The exception itself goes to the box log.

AGE_HINT = "expected a cursor, an age such as -30s, or 'now'"


def parse_since(raw, capture):
    """Turn a ``since`` query value into ``(cursor, problem)``.

    Accepts a cursor (``1234``), an age (``-30s``, ``-2m``, ``-30``), ``now``
    (only lines that arrive from here on), or nothing (everything held, cursor
    None). ``problem`` is a fixed message, or None when the value parsed.
    """
    if raw is None or raw == '':
        return None, None
    raw = str(raw).strip().lower()
    if raw in ('now', 'end'):
        return capture.buffer.next_seq, None
    if raw.startswith('-'):
        body = raw[1:]
        scale = 1.0
        if body.endswith('ms'):
            body, scale = body[:-2], 0.001
        elif body.endswith('s'):
            body = body[:-1]
        elif body.endswith('m'):
            body, scale = body[:-1], 60.0
        elif body.endswith('h'):
            body, scale = body[:-1], 3600.0
        seconds = _to_number(body, float)
        if seconds is None or not seconds >= 0 or seconds == float('inf'):
            return None, f'since: not an age; {AGE_HINT}'
        return capture.buffer.cursor_for_age(seconds * scale), None
    value = _to_number(raw, int)
    if value is None:
        return None, f'since: {AGE_HINT}'
    if value < 0:
        return None, 'since: a cursor is never negative; use -30s for an age'
    return value, None


def _to_number(raw, kind):
    """``kind(raw)``, or None when *raw* is not that kind of number."""
    try:
        return kind(raw)
    except (TypeError, ValueError):
        return None


def _float_arg(name, default, lo, hi):
    """``(value, problem)`` for float query parameter *name*."""
    raw = request.args.get(name)
    if raw is None or raw == '':
        return default, None
    value = _to_number(raw, float)
    if value is None:
        return None, f'{name}: not a number'
    if not lo <= value <= hi:
        return None, f'{name}: must be between {lo} and {hi}'
    return value, None


def _int_arg(name, lo, hi):
    """``(value, problem)`` for integer query parameter *name*."""
    raw = request.args.get(name)
    if raw is None or raw == '':
        return None, None
    value = _to_number(raw, int)
    if value is None:
        return None, f'{name}: not an integer'
    if not lo <= value <= hi:
        return None, f'{name}: must be between {lo} and {hi}'
    return value, None


def _compile_until(raw):
    """``(pattern, problem)`` for the ``until`` query parameter."""
    if not raw:
        return None, None
    try:
        return re.compile(raw), None
    except re.error:
        return None, 'until: not a valid regular expression'


def _hex_payload(raw):
    """``(bytes, problem)`` for a ``data_hex`` body value."""
    try:
        return bytes.fromhex(str(raw)), None
    except ValueError:
        return None, 'data_hex: not an even number of hex digits'


def _truthy(raw):
    return str(raw or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _error(message, status, code, **extra):
    body = {'error': message, 'code': code}
    body.update(extra)
    return jsonify(body), status


def _start(net):
    """The capture for *net*, started if needed, or an error reply."""
    try:
        return registry.get_or_start(net), None
    except registry.UnknownConsole:
        logger.info('console %s: not a saved uart net', net, exc_info=True)
        return None, _error(f'{net!r} is not a saved uart net on this box', 404,
                            'not_found', net=net)
    except FileNotFoundError:
        logger.warning('console %s: UART device not found', net, exc_info=True)
        return None, _error(f'UART device for net {net!r} not found', 503,
                            'device_missing', net=net)


def register_console_routes(app: Flask) -> None:

    @app.route('/console', methods=['GET'])
    def console_list():
        return jsonify({'consoles': [c.status() for c in registry.all_captures()]})

    @app.route('/console/<net>', methods=['GET'])
    def console_read(net):
        wait, problem = _float_arg('wait', 0.0, 0.0, MAX_WAIT_S)
        if problem is None:
            max_lines, problem = _int_arg('max_lines', 1, MAX_LINES_CAP)
        if problem is None:
            until, problem = _compile_until(request.args.get('until'))
        if problem is not None:
            return _error(problem, 400, 'bad_request')
        follow = _truthy(request.args.get('follow'))

        cap, err = _start(net)
        if err is not None:
            return err
        since, problem = parse_since(request.args.get('since'), cap)
        if problem is not None:
            return _error(problem, 400, 'bad_request')

        cap.touch()
        result = cap.buffer.read(
            since, until=until, timeout=wait,
            max_lines=max_lines if max_lines is not None else MAX_LINES_CAP,
            return_on_data=follow)
        cap.touch()
        body = result.to_dict()
        body.update({
            'net': net,
            'state': cap.state,
            'first_cursor': cap.buffer.first_seq,
        })
        if cap.last_error:
            body['last_error'] = cap.last_error
        return jsonify(body)

    @app.route('/console/<net>/write', methods=['POST'])
    def console_write(net):
        data, problem = json_object_body()
        if problem:
            return _error(problem, 400, 'bad_request')
        holder = str(data.get('holder') or request.remote_addr or 'anonymous')
        if data.get('release'):
            cap = registry.get(net)
            released = bool(cap and cap.release_write(holder))
            return jsonify({'net': net, 'released': released})
        if 'data_hex' in data:
            payload, problem = _hex_payload(data['data_hex'])
            if problem is not None:
                return _error(problem, 400, 'bad_request')
        elif 'text' in data:
            payload = str(data['text']).encode('utf-8')
        else:
            return _error('give text or data_hex', 400, 'bad_request')
        cap, err = _start(net)
        if err is not None:
            return err
        cap.wait_running(2.0)
        try:
            written = cap.write(holder, payload, newline=bool(data.get('newline')))
        except WriteInUse:
            held_by = cap.writer() or 'another client'
            return _error(f'another client is writing to console {net!r}: {held_by}',
                          409, 'write_in_use', net=net, held_by=held_by)
        except ConsoleNotRunning:
            state = cap.write_state()
            return _error(f'console {net!r} is {state}; it cannot be written now',
                          409, 'not_running', net=net, state=state,
                          last_error=cap.last_error)
        except Exception:  # noqa: BLE001 -- a device error, logged here
            logger.exception('console %s: write failed', net)
            return _error(f'write to console {net!r} failed; see the box log',
                          500, 'write_failed', net=net)
        return jsonify({'net': net, 'written': written,
                        'cursor': cap.buffer.next_seq, 'holder': holder})

    @app.route('/console/<net>/pause', methods=['POST'])
    def console_pause(net):
        data, problem = json_object_body()
        if problem:
            return _error(problem, 400, 'bad_request')
        lease = str(data.get('lease') or '')
        if not lease:
            return _error('lease is required', 400, 'bad_request')
        pid = data.get('pid')
        if pid is not None and not isinstance(pid, int):
            return _error('pid must be an integer', 400, 'bad_request')
        paused = registry.pause_for(
            lease, name=net, device_path=data.get('device_path') or None,
            reason=str(data.get('reason') or lease), pid=pid)
        return jsonify({'net': net, 'paused': paused})

    @app.route('/console/<net>/resume', methods=['POST'])
    def console_resume(net):
        data, problem = json_object_body()
        if problem:
            return _error(problem, 400, 'bad_request')
        lease = str(data.get('lease') or '')
        if not lease:
            return _error('lease is required', 400, 'bad_request')
        return jsonify({'net': net, 'resumed': registry.resume(lease)})

    @app.route('/console/<net>', methods=['DELETE'])
    def console_stop(net):
        if not registry.stop(net):
            return _error(f'no console capture is running for {net!r}', 404,
                          'not_found', net=net)
        return jsonify({'net': net, 'stopped': True})
