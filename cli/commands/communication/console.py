# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager console

Read a DUT's console from the box's console capture: many readers at once,
with history, timestamps and a cursor to continue from.
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from urllib.parse import quote

import click
import requests

from ... import exit_codes
from ...core.net_group import NetCommand
from ...core.net_helpers import json_object, resolve_box, resolve_box_locked
from ...core.param_types import FiniteFloatRange
from ...context import get_default_net
from ...errors import connection_error, die
from ...output import emit, errors_as_json, wants_json, json_flag_default

#: Longest single long poll asked of the box (it caps at 60 s).
POLL_S = 25.0
#: Lines asked for per poll.
POLL_LINES = 5000

_SINCE_RE = re.compile(r'^(now|end|\d+|-\d+(\.\d+)?(ms|s|m|h)?)$', re.IGNORECASE)


def _validate_since(ctx, param, value):
    if value is None:
        return None
    if not _SINCE_RE.match(value.strip()):
        raise click.BadParameter(
            "expected a cursor (e.g. 1234), an age (e.g. -30s, -2m), or 'now'")
    return value.strip()


def _validate_until(ctx, param, value):
    if value is None:
        return None
    try:
        re.compile(value)
    except re.error as e:
        raise click.BadParameter(f'not a valid regular expression: {e}')
    return value


class _Box:
    """The /console endpoints of one box."""

    def __init__(self, ip: str):
        from ...gateway_auth import auth_headers_for_box
        self.ip = ip
        self.base = f'http://{ip}:9000/console'
        self.headers = auth_headers_for_box(ip)

    def _call(self, method, url, *, timeout, **kw):
        from ...box_storage import _check_gateway
        try:
            resp = requests.request(method, url, timeout=timeout,
                                    headers=self.headers, **kw)
            return _check_gateway(resp, self.ip)
        except requests.RequestException as e:
            raise connection_error(e, self.ip) from None

    def _fail(self, resp, net, action):
        body = json_object(resp) or {}
        code = body.get('code')
        error = body.get('error')
        if resp.status_code in (404, 405) and code is None:
            die(f"The box at {self.ip} has no console service.",
                cause='It runs a lager version from before `lager console`.',
                fixes=[f'Update the box: lager update --box {self.ip}'],
                exit_code=exit_codes.NOT_SUPPORTED)
        if code == 'not_found':
            die(f"No uart net named '{net}' on the box.",
                cause=error, fixes=[f'List the uart nets: lager uart --box {self.ip}'],
                exit_code=exit_codes.NOT_FOUND)
        if code == 'device_missing':
            die(f"The serial adapter for '{net}' is not connected to the box.",
                cause=error, fixes=['Check the adapter cable, then: lager instruments'],
                exit_code=exit_codes.NOT_FOUND)
        if code == 'write_in_use':
            die(f"Another client is writing to the console of '{net}'.",
                cause=f"Held by {body.get('held_by')}. The write lease ends 30 s "
                      f"after that client's last write.",
                fixes=['Wait and retry, or read without --send.'],
                exit_code=exit_codes.LOCKED)
        if code == 'not_running':
            die(f"The console of '{net}' is {body.get('state') or 'not running'}, "
                f"so it cannot be written now.",
                cause=body.get('last_error') or 'Another session (lager uart, a '
                      'script) has the port.',
                fixes=['Check which session holds it: lager uart --sessions'],
                exit_code=exit_codes.FAILURE)
        die(f"The box could not {action} the console of '{net}'.",
            cause=f'HTTP {resp.status_code}' + (f': {error}' if error else ''))

    def list(self):
        resp = self._call('GET', self.base, timeout=10)
        if resp.status_code != 200:
            self._fail(resp, '', 'list')
        body = json_object(resp)
        if body is None or not isinstance(body.get('consoles'), list):
            die(f'The box at {self.ip} answered /console with something other than a list.')
        return body['consoles']

    def read(self, net, *, since=None, until=None, wait=0.0, max_lines=None, follow=False):
        params = {'wait': f'{wait:.3f}'}
        if since is not None:
            params['since'] = since
        if until is not None:
            params['until'] = until
        if max_lines is not None:
            params['max_lines'] = str(max_lines)
        if follow:
            params['follow'] = '1'
        resp = self._call('GET', f'{self.base}/{quote(net, safe="")}',
                          params=params, timeout=wait + 15)
        if resp.status_code != 200:
            self._fail(resp, net, 'read')
        body = json_object(resp)
        if body is None or not isinstance(body.get('lines'), list):
            die(f"The box answered the console read of '{net}' with something "
                f"other than lines.")
        return body

    def write(self, net, text, holder):
        resp = self._call('POST', f'{self.base}/{quote(net, safe="")}/write',
                          json={'text': text, 'newline': True, 'holder': holder},
                          timeout=15)
        if resp.status_code != 200:
            self._fail(resp, net, 'write to')
        return json_object(resp) or {}


def _fmt_time(t: float) -> str:
    return datetime.fromtimestamp(t).strftime('%H:%M:%S.%f')[:-3]


def _print_line(line: dict, timestamps: bool) -> None:
    text = line.get('text', '')
    if timestamps:
        click.echo(f"{_fmt_time(float(line.get('t', 0)))}  {text}")
    else:
        click.echo(text)


def _show_list(consoles) -> None:
    if not consoles:
        click.echo('No console capture runs on this box.')
        click.echo('Start one by reading a uart net: lager console NET --box BOX')
        return
    for c in consoles:
        buf = c.get('buffer') or {}
        src = c.get('source') or {}
        extra = []
        if c.get('writer'):
            extra.append(f"writer {c['writer']}")
        if c.get('pauses'):
            extra.append('paused by ' + ', '.join(p.get('reason') or p.get('id')
                                                  for p in c['pauses']))
        if c.get('last_error'):
            extra.append(f"error: {c['last_error']}")
        click.echo(f"{c.get('net')}: {c.get('state')} on {src.get('device_path') or '?'}, "
                   f"{buf.get('lines', 0)} lines held, cursor {buf.get('next_cursor', 0)}"
                   + (f" ({'; '.join(extra)})" if extra else ''))


@click.command(cls=NetCommand)
@click.argument('NETNAME', required=False, metavar='[NET_NAME]')
@click.pass_context
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--since', default=None, callback=_validate_since, metavar='CURSOR|AGE|now',
              help='Start at this cursor (from a previous next_cursor), this far back '
                   "(-30s, -2m), or 'now' for only new lines. Default: everything the box "
                   "holds; with --until, --follow or --send: 'now'")
@click.option('--until', 'until_pattern', default=None, callback=_validate_until,
              metavar='REGEX',
              help='Wait for a line matching this regular expression, then exit 0. '
                   'With --duration, exit 5 if it does not appear in time')
@click.option('--duration', type=FiniteFloatRange(min=0.1), default=None, metavar='SECONDS',
              help='Read for at most this many seconds')
@click.option('--max-lines', type=click.IntRange(min=1), default=None,
              help='Stop after this many lines')
@click.option('--follow', '-f', is_flag=True, default=False,
              help='Keep printing new lines until Ctrl+C (or --duration, --until)')
@click.option('--send', default=None, metavar='TEXT',
              help="Write TEXT and the net's line ending to the device first, then read "
                   'what follows it')
@click.option('--timestamps', '-t', is_flag=True, default=False,
              help='Prefix each line with the time the box received it')
@click.option('--json', 'json_output', is_flag=True, default=json_flag_default,
              help='Print one JSON object: the lines (cursor, time, text) and next_cursor')
def console(ctx, netname, box, since, until_pattern, duration, max_lines, follow, send,
            timestamps, json_output):
    """Read a DUT console from the box's capture.

    The box keeps the recent output of a uart net (about 1 MiB) with a
    timestamp and a cursor on each line. Any number of readers share it, so
    reading never takes the port from anyone else. The first read of a net
    starts its capture; an unread capture stops after 10 minutes.

    With no NET_NAME, lists the captures running on the box.

    For a script or an AI agent: pass the reply's next_cursor as --since to
    continue exactly where the last read stopped, and use --until with
    --duration to wait for a line such as a boot banner.
    """
    as_json = wants_json(json_output)
    if send is not None and until_pattern is None and duration is None and max_lines is None:
        raise click.UsageError(
            '--send needs --until, --duration or --max-lines, so the read that '
            'follows it ends.')
    if not netname:
        netname = get_default_net(ctx, 'uart')

    if not netname:
        if send is not None:
            raise click.UsageError('--send needs a NET_NAME.')
        ip = resolve_box(ctx, box, read_only=True)
        consoles = _Box(ip).list()
        emit({'consoles': consoles}, human=lambda d: _show_list(d['consoles']),
             local_json=json_output)
        return

    if send is not None:
        # A write changes the DUT: take the box's command lock, as `uart --send` does.
        ip = resolve_box_locked(ctx, box, 'console')
    else:
        ip = resolve_box(ctx, box, read_only=True)
    api = _Box(ip)

    waits = until_pattern is not None or follow or duration is not None
    cursor = since
    if send is not None:
        from ...box_storage import get_lock_holder
        if since is None:
            # Read from just before the write, so the reply is not missed.
            cursor = str(api.read(netname, since='now', wait=0, max_lines=1)['next_cursor'])
        api.write(netname, send, get_lock_holder())
        waits = True
    elif since is None and (until_pattern is not None or follow):
        cursor = 'now'

    deadline = time.monotonic() + duration if duration is not None else None
    collected = []
    last = {}
    reason = 'end'
    truncated = False
    try:
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if waits:
                if remaining is not None and remaining <= 0:
                    reason = 'duration'
                    break
                wait = POLL_S if remaining is None else max(0.0, min(POLL_S, remaining))
            else:
                wait = 0.0
            want = POLL_LINES
            if max_lines is not None:
                want = min(want, max_lines - len(collected))
            body = api.read(netname, since=cursor, until=until_pattern, wait=wait,
                            max_lines=want, follow=follow and until_pattern is None)
            last = body
            truncated = truncated or bool(body.get('truncated'))
            cursor = str(body['next_cursor'])
            lines = body['lines']
            collected.extend(lines)
            if not as_json:
                for line in lines:
                    _print_line(line, timestamps)
            if body.get('reason') == 'matched':
                reason = 'matched'
                break
            if max_lines is not None and len(collected) >= max_lines:
                reason = 'max_lines'
                break
            if body.get('reason') == 'closed':
                reason = 'closed'
                break
            if not waits and body.get('reason') != 'max_lines':
                reason = 'end'
                break
    except KeyboardInterrupt:
        reason = 'interrupted'

    if until_pattern is not None and reason in ('duration', 'closed'):
        tail = '\n'.join(line.get('text', '') for line in collected[-20:])
        die('the --until pattern did not appear before --duration ended.'
            if reason == 'duration' else
            'the console capture stopped before the --until pattern appeared.',
            cause=f'Read {len(collected)} lines. The last of them: {tail[-2000:]!r}',
            fixes=[f'Continue from where this read stopped: --since {cursor}'],
            exit_code=exit_codes.TIMEOUT if reason == 'duration' else exit_codes.FAILURE)

    if truncated and not as_json and not errors_as_json():
        click.secho('[lager] some lines were dropped from the box buffer before they '
                    'were read', fg='yellow', err=True)

    if as_json:
        out = {
            'net': netname,
            'lines': collected,
            'next_cursor': last.get('next_cursor'),
            'first_cursor': last.get('first_cursor'),
            'truncated': truncated,
            'stopped_by': reason,
            'state': last.get('state'),
        }
        if until_pattern is not None:
            out['matched'] = reason == 'matched'
        if last.get('last_error'):
            out['last_error'] = last['last_error']
        emit(out, local_json=True)
    if reason == 'interrupted':
        ctx.exit(130)


console.net_examples = [
    'lager console uart1 --box <BOX>                       (everything the box holds)',
    'lager console uart1 --since -30s --timestamps --box <BOX>',
    "lager console uart1 --until 'Booted' --duration 20 --box <BOX>",
    "lager console uart1 --send 'version' --until 'v[0-9.]+' --duration 5 --box <BOX>",
    'lager console uart1 --since 1234 --json --box <BOX>    (continue from a cursor)',
    'lager console uart1 --follow --box <BOX>',
    'lager console --box <BOX>                              (running captures)',
]
