# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager console`: reading the box's console capture.

The box side is a fake that holds a list of lines and answers the long poll
the way /console/<net> does (cursor, until, max_lines). No box is touched.
"""

from __future__ import annotations

import importlib
import json
import re

import pytest
import requests
from click.testing import CliRunner

from cli import exit_codes

console_cmd = importlib.import_module('cli.commands.communication.console')


class FakeConsoleBox:
    def __init__(self, lines=(), arrive=()):
        self.lines = list(lines)
        #: Lines that "arrive" one per poll after the first.
        self.arrive = list(arrive)
        self.requests = []
        self.writes = []
        self.status = 200
        self.error = None

    def _resp(self, payload, status=200):
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(payload).encode()
        resp.headers['Content-Type'] = 'application/json'
        return resp

    def _line(self, i):
        return {'seq': i, 't': 1_700_000_000.0 + i, 'text': self.lines[i]}

    def request(self, method, url, params=None, json=None, **kw):
        self.requests.append((method, url, dict(params or {}), json))
        if self.error is not None:
            return self._resp(self.error, self.status)
        if method == 'POST' and url.endswith('/write'):
            self.writes.append(json)
            return self._resp({'written': len(json['text']) + 1, 'cursor': len(self.lines)})
        if url.endswith('/console'):
            return self._resp({'consoles': [
                {'net': 'uart1', 'state': 'running', 'source': {'device_path': '/dev/ttyUSB0'},
                 'buffer': {'lines': len(self.lines), 'next_cursor': len(self.lines)}}]})
        params = params or {}
        if len(self.requests) > 1 and self.arrive:
            self.lines.append(self.arrive.pop(0))
        since = params.get('since')
        n = len(self.lines)
        if since in (None, ''):
            cur = 0
        elif since == 'now':
            cur = n
        elif since.startswith('-'):
            cur = 0
        else:
            cur = min(int(since), n)
        until = re.compile(params['until']) if params.get('until') else None
        max_lines = int(params.get('max_lines', 10**9))
        out, reason = [], 'timeout'
        while cur < n:
            out.append(self._line(cur))
            cur += 1
            if until and until.search(out[-1]['text']):
                reason = 'matched'
                break
            if len(out) >= max_lines:
                reason = 'max_lines'
                break
        return self._resp({'net': 'uart1', 'lines': out, 'next_cursor': cur,
                           'truncated': False, 'reason': reason, 'state': 'running',
                           'first_cursor': 0})


@pytest.fixture
def box(monkeypatch):
    fake = FakeConsoleBox()
    monkeypatch.setattr(console_cmd, 'resolve_box', lambda ctx, box, read_only=False: '192.0.2.10')
    locks = []
    monkeypatch.setattr(console_cmd, 'resolve_box_locked',
                        lambda ctx, box, name: locks.append(name) or '192.0.2.10')
    fake.locks = locks
    import cli.gateway_auth as ga
    import cli.box_storage as bs
    monkeypatch.setattr(ga, 'auth_headers_for_box', lambda ip, *a, **k: {})
    monkeypatch.setattr(bs, '_check_gateway', lambda resp, ip, **k: resp)
    monkeypatch.setattr(bs, 'get_lock_holder', lambda: 'agent-a@host')
    monkeypatch.setattr(requests, 'request', fake.request)
    monkeypatch.setattr(console_cmd.time, 'sleep', lambda s: None)
    return fake


def run(*args):
    from cli.main import cli
    return CliRunner().invoke(cli, ['console', *args, '--box', 'bench-a'],
                              catch_exceptions=False)


def test_a_plain_read_prints_everything_held_and_takes_no_lock(box):
    box.lines = ['boot', 'ready']
    r = run('uart1')
    assert r.exit_code == 0
    assert r.output.splitlines() == ['boot', 'ready']
    assert box.locks == []
    assert box.requests[0][2]['wait'] == '0.000'


def test_json_is_one_object_with_the_next_cursor(box):
    box.lines = ['boot', 'ready']
    r = run('uart1', '--json')
    assert r.exit_code == 0
    obj = json.loads(r.output)
    assert [l['text'] for l in obj['lines']] == ['boot', 'ready']
    assert obj['next_cursor'] == 2 and obj['stopped_by'] == 'end' and obj['net'] == 'uart1'


def test_since_is_passed_through(box):
    box.lines = ['a', 'b', 'c']
    r = run('uart1', '--since', '1', '--json')
    assert [l['text'] for l in json.loads(r.output)['lines']] == ['b', 'c']
    assert box.requests[0][2]['since'] == '1'


def test_until_starts_from_now_and_exits_0_on_a_match(box):
    box.lines = ['READY old']
    box.arrive = ['booting', 'READY new']
    r = run('uart1', '--until', 'READY', '--duration', '5', '--json')
    assert r.exit_code == 0, r.output
    obj = json.loads(r.output)
    assert obj['matched'] is True and obj['stopped_by'] == 'matched'
    assert [l['text'] for l in obj['lines']] == ['booting', 'READY new']
    assert box.requests[0][2]['since'] == 'now'


def test_until_that_never_matches_is_a_timeout_envelope(box, monkeypatch):
    clock = {'t': 0.0}
    monkeypatch.setattr(console_cmd.time, 'monotonic', lambda: clock['t'])
    real = box.request

    def advancing(*a, **k):
        clock['t'] += 2.0
        return real(*a, **k)
    monkeypatch.setattr(requests, 'request', advancing)
    box.arrive = ['still booting']
    r = CliRunner().invoke(__import__('cli.main', fromlist=['cli']).cli,
                           ['--output', 'json', 'console', 'uart1', '--until', 'NEVER',
                            '--duration', '3', '--box', 'bench-a'])
    assert r.exit_code == exit_codes.TIMEOUT
    assert r.stdout == ''
    env = json.loads(r.stderr.strip().splitlines()[-1])['error']
    assert env['code'] == 'timeout' and 'still booting' in env['cause']
    assert env['fixes'][0].startswith('Continue from where this read stopped: --since ')


def test_send_writes_then_reads_the_reply_under_the_lock(box):
    box.lines = ['old prompt']
    box.arrive = ['version 1.2']
    r = run('uart1', '--send', 'version', '--until', r'version \d', '--duration', '5')
    assert r.exit_code == 0, r.output
    assert box.writes == [{'text': 'version', 'newline': True, 'holder': 'agent-a@host'}]
    assert r.output.splitlines() == ['version 1.2']
    assert box.locks == ['console']


def test_send_needs_a_bound(box):
    r = run('uart1', '--send', 'version')
    assert r.exit_code == exit_codes.USAGE


def test_max_lines(box):
    box.lines = ['a', 'b', 'c']
    r = run('uart1', '--max-lines', '2', '--json')
    obj = json.loads(r.output)
    assert [l['text'] for l in obj['lines']] == ['a', 'b'] and obj['stopped_by'] == 'max_lines'


def test_timestamps(box):
    box.lines = ['a']
    r = run('uart1', '-t')
    assert re.match(r'^\d\d:\d\d:\d\d\.\d{3}  a$', r.output.strip())


def test_no_net_lists_the_running_captures(box):
    box.lines = ['a']
    r = run('--json')
    assert json.loads(r.output)['consoles'][0]['net'] == 'uart1'


@pytest.mark.parametrize('since', ['yesterday', '-', '1.5'])
def test_a_bad_since_is_a_usage_error(box, since):
    assert run('uart1', '--since', since).exit_code == exit_codes.USAGE


def test_a_bad_until_is_a_usage_error(box):
    assert run('uart1', '--until', '(').exit_code == exit_codes.USAGE


@pytest.mark.parametrize('payload,status,code', [
    ({'error': "Net 'x' not found", 'code': 'not_found'}, 404, exit_codes.NOT_FOUND),
    ({'error': 'no adapter', 'code': 'device_missing'}, 503, exit_codes.NOT_FOUND),
    ({}, 404, exit_codes.NOT_SUPPORTED),          # a box from before /console
    ({'error': 'boom'}, 500, exit_codes.FAILURE),
])
def test_box_errors_map_to_exit_codes(box, payload, status, code):
    box.error, box.status = payload, status
    assert run('uart1').exit_code == code


def test_a_held_write_lease_is_exit_locked(box):
    box.error, box.status = {'error': 'in use', 'code': 'write_in_use', 'held_by': 'b'}, 409
    r = run('uart1', '--send', 'x', '--duration', '1')
    assert r.exit_code == exit_codes.LOCKED


def test_send_is_actuate_and_a_read_is_read():
    from cli.agent.safety import classify_call, READ, ACTUATE
    assert classify_call('console', {}) == READ
    assert classify_call('console', {'send': 'x'}) == ACTUATE
