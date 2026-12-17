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


class BadRequest(ValueError):
    pass


def parse_since(raw, capture):
    """Turn a ``since`` query value into a cursor (or None for the oldest line).

    Accepts a cursor (``1234``), an age (``-30s``, ``-2m``, ``-30``), ``now``
    (only lines that arrive from here on), or nothing (everything held).
    """
    if raw is None or raw == '':
        return None
    raw = str(raw).strip().lower()
    if raw in ('now', 'end'):
        return capture.buffer.next_seq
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
        try:
            seconds = float(body) * scale
        except ValueError:
            raise BadRequest(f'since: not an age: {raw!r}')
        if not seconds >= 0 or seconds == float('inf'):
            raise BadRequest(f'since: not an age: {raw!r}')
        return capture.buffer.cursor_for_age(seconds)
    try:
        value = int(raw)
    except ValueError:
        raise BadRequest(f"since: expected a cursor, an age such as -30s, or 'now'; got {raw!r}")
    if value < 0:
        raise BadRequest('since: a cursor is never negative; use -30s for an age')
    return value


def _float_arg(name, default, lo, hi):
    raw = request.args.get(name)
    if raw is None or raw == '':
        return default
    try:
        value = float(raw)
    except ValueError:
        raise BadRequest(f'{name}: not a number: {raw!r}')
    if not lo <= value <= hi:
        raise BadRequest(f'{name}: must be between {lo} and {hi}')
    return value


def _int_arg(name, lo, hi):
    raw = request.args.get(name)
    if raw is None or raw == '':
        return None
    try:
        value = int(raw)
    except ValueError:
        raise BadRequest(f'{name}: not an integer: {raw!r}')
    if not lo <= value <= hi:
        raise BadRequest(f'{name}: must be between {lo} and {hi}')
    return value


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
    except registry.UnknownConsole as e:
        return None, _error(str(e), 404, 'not_found', net=net)
    except FileNotFoundError as e:
        return None, _error(f'UART device for net {net!r} not found: {e}', 503,
                            'device_missing', net=net)


def register_console_routes(app: Flask) -> None:

    @app.route('/console', methods=['GET'])
    def console_list():
        return jsonify({'consoles': [c.status() for c in registry.all_captures()]})

    @app.route('/console/<net>', methods=['GET'])
    def console_read(net):
        try:
            wait = _float_arg('wait', 0.0, 0.0, MAX_WAIT_S)
            max_lines = _int_arg('max_lines', 1, MAX_LINES_CAP)
            until_raw = request.args.get('until')
            until = None
            if until_raw:
                try:
                    until = re.compile(until_raw)
                except re.error as e:
                    raise BadRequest(f'until: not a valid regular expression: {e}')
            follow = _truthy(request.args.get('follow'))
        except BadRequest as e:
            return _error(str(e), 400, 'bad_request')

        cap, err = _start(net)
        if err is not None:
            return err
        try:
            since = parse_since(request.args.get('since'), cap)
        except BadRequest as e:
            return _error(str(e), 400, 'bad_request')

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
            try:
                payload = bytes.fromhex(str(data['data_hex']))
            except ValueError as e:
                return _error(f'data_hex: {e}', 400, 'bad_request')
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
        except WriteInUse as e:
            return _error(str(e), 409, 'write_in_use', net=net, held_by=e.held_by)
        except ConsoleNotRunning as e:
            return _error(str(e), 409, 'not_running', net=net, state=cap.state,
                          last_error=cap.last_error)
        except Exception as e:  # noqa: BLE001 -- a device error, reported
            logger.exception('console %s: write failed', net)
            return _error(f'write failed: {e}', 500, 'write_failed', net=net)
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
