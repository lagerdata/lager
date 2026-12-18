# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Listing a box's final run records, and how many it keeps.

``lager runs list`` reads ``GET :5000/run-records``, which pages through
final/ newest first by boxSequence. ``{"keep": N}`` in run_records/policy.json
sets how many records and run output folders the box keeps (500 by default).
"""

import gzip
import io
import json
import os
import sys

import pytest

_BOX_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box'))
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager.python import run_record as rr  # noqa: E402
from lager.python.service import PythonServiceHandler  # noqa: E402


def _final(root, seq, **extra):
    final = os.path.join(root, 'final')
    os.makedirs(final, exist_ok=True)
    record = {
        'schema': rr.SCHEMA, 'runId': f'run-{seq}', 'boxSequence': seq, 'state': 'final',
        'startedAt': f'2026-12-18T00:00:{seq:02d}.000000Z', 'finishedAt': None,
        'exit': {'code': 0, 'reason': 'exited'}, 'code': {'entrypoint': 'main.py'},
        'clientAsserted': None,
    }
    record.update(extra)
    with open(os.path.join(final, f'run-{seq}.json'), 'w') as f:
        json.dump(record, f)
    return record


def _policy(root, body):
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, 'policy.json'), 'w') as f:
        f.write(body if isinstance(body, str) else json.dumps(body))


class TestListFinal:
    def test_newest_first_by_sequence_with_paging(self, tmp_path):
        root = str(tmp_path)
        for seq in (3, 1, 5, 2, 4):
            _final(root, seq)
        page, nxt = rr.list_final(root, limit=2)
        assert [s['boxSequence'] for s in page] == [5, 4] and nxt == 4
        page, nxt = rr.list_final(root, limit=2, before=nxt)
        assert [s['boxSequence'] for s in page] == [3, 2] and nxt == 2
        page, nxt = rr.list_final(root, limit=2, before=nxt)
        assert [s['boxSequence'] for s in page] == [1] and nxt is None

    def test_summary_fields(self, tmp_path):
        root = str(tmp_path)
        firmware = [{'net': 'debug1', 'state': 'flashed', 'sha256': 'a' * 64}]
        _final(root, 7, code={'entrypoint': '.', 'runner': 'pytest'},
               exit={'code': 12, 'reason': 'exited'},
               resultsSummary={'passed': 1, 'failed': 1, 'total': 2},
               dutState={'firmware': firmware},
               clientAsserted={'labels': {'execution': 'EX-1'}})
        (summary,), _ = rr.list_final(root)
        assert summary == {
            'runId': 'run-7', 'boxSequence': 7, 'startedAt': '2026-12-18T00:00:07.000000Z',
            'finishedAt': None, 'exit': {'code': 12, 'reason': 'exited'},
            'entrypoint': '.', 'runner': 'pytest',
            'resultsSummary': {'passed': 1, 'failed': 1, 'total': 2},
            'firmware': firmware, 'labels': {'execution': 'EX-1'},
        }

    def test_an_unreadable_record_is_left_out(self, tmp_path):
        root = str(tmp_path)
        _final(root, 1)
        with open(os.path.join(root, 'final', 'broken.json'), 'w') as f:
            f.write('{not json')
        with open(os.path.join(root, 'final', 'list.json'), 'w') as f:
            f.write('[]')
        page, _ = rr.list_final(root)
        assert [s['runId'] for s in page] == ['run-1']

    def test_no_final_dir_is_an_empty_list(self, tmp_path):
        assert rr.list_final(str(tmp_path / 'none')) == ([], None)

    def test_a_record_rewritten_is_read_again(self, tmp_path):
        root = str(tmp_path)
        _final(root, 1)
        rr.list_final(root)
        path = os.path.join(root, 'final', 'run-1.json')
        _final(root, 1, exit={'code': 3, 'reason': 'exited'})
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        (summary,), _ = rr.list_final(root)
        assert summary['exit']['code'] == 3

    def test_limit_is_clamped(self, tmp_path):
        root = str(tmp_path)
        for seq in range(3):
            _final(root, seq)
        assert len(rr.list_final(root, limit=0)[0]) == 1
        assert len(rr.list_final(root, limit=10**6)[0]) == 3


class TestKeep:
    def test_default(self, tmp_path):
        assert rr.read_keep(str(tmp_path)) == rr.FINAL_KEEP

    @pytest.mark.parametrize('body, expected', [
        ({'keep': 50}, 50),
        ({'keep': 1}, rr.KEEP_MIN),
        ({'keep': 10**9}, rr.KEEP_MAX),
        ({'keep': '50'}, rr.FINAL_KEEP),
        ({'keep': True}, rr.FINAL_KEEP),
        ({'keep': 50.5}, rr.FINAL_KEEP),
        ({'mode': 'collected'}, rr.FINAL_KEEP),
        ('not json', rr.FINAL_KEEP),
        ('[]', rr.FINAL_KEEP),
    ])
    def test_policy_value(self, tmp_path, body, expected):
        _policy(str(tmp_path), body)
        assert rr.read_keep(str(tmp_path)) == expected

    def test_keep_does_not_change_the_mode(self, tmp_path):
        _policy(str(tmp_path), {'keep': 20, 'mode': 'collected'})
        assert rr.read_mode(str(tmp_path)) == rr.MODE_COLLECTED

    def test_publish_prunes_to_keep(self, tmp_path):
        root = str(tmp_path)
        _policy(root, {'keep': rr.KEEP_MIN})
        for seq in range(rr.KEEP_MIN + 3):
            record = _final(root, seq)
            path = os.path.join(root, 'final', f'run-{seq}.json')
            os.utime(path, (seq, seq))
        rr.publish_final(root, dict(record, runId='run-new', boxSequence=99), rr.MODE_LOCAL)
        assert len(os.listdir(os.path.join(root, 'final'))) == rr.KEEP_MIN

    def test_output_folders_follow_keep(self, tmp_path, monkeypatch):
        records = tmp_path / 'records'
        outputs = tmp_path / 'outputs'
        monkeypatch.setenv(rr.ROOT_ENV, str(records))
        monkeypatch.setenv(rr.OUTPUT_ROOT_ENV, str(outputs))
        _policy(str(records), {'keep': rr.KEEP_MIN})
        for i in range(rr.KEEP_MIN + 2):
            folder = outputs / f'old-{i}'
            folder.mkdir(parents=True)
            os.utime(folder, (i, i))
        rr.prepare_output_dir('new-run')
        assert len(os.listdir(outputs)) == rr.KEEP_MIN


def _handler(path, accept=''):
    handler = PythonServiceHandler.__new__(PythonServiceHandler)
    handler.path = path
    handler.command = 'GET'
    handler.requestline = f'GET {path} HTTP/1.1'
    handler.request_version = 'HTTP/1.1'
    handler.headers = {'Accept-Encoding': accept}
    handler.client_address = ('127.0.0.1', 0)
    handler.wfile = io.BytesIO()
    handler._sent = {}
    handler._errors = []
    handler.send_response = lambda status: handler._sent.setdefault('status', status)
    handler.send_header = lambda k, v: handler._sent.setdefault('headers', {}).__setitem__(k, v)
    handler.end_headers = lambda: None
    handler.send_error_response = lambda status, msg: handler._errors.append((status, msg))
    return handler


def _body(handler):
    raw = handler.wfile.getvalue()
    if handler._sent.get('headers', {}).get('Content-Encoding') == 'gzip':
        raw = gzip.decompress(raw)
    return json.loads(raw)


class TestEndpoint:
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path, monkeypatch):
        monkeypatch.setenv(rr.ROOT_ENV, str(tmp_path))
        for seq in range(1, 6):
            _final(str(tmp_path), seq)

    def test_list_pages(self):
        handler = _handler('/run-records?limit=2')
        handler.do_GET()
        body = _body(handler)
        assert [r['boxSequence'] for r in body['records']] == [5, 4]
        assert body['next'] == 4 and body['keep'] == rr.FINAL_KEEP
        handler = _handler(f"/run-records?limit=2&before={body['next']}", accept='gzip')
        handler.do_GET()
        assert handler._sent['headers']['Content-Encoding'] == 'gzip'
        assert [r['boxSequence'] for r in _body(handler)['records']] == [3, 2]

    def test_no_query_is_the_default_page(self):
        handler = _handler('/run-records')
        handler.do_GET()
        assert len(_body(handler)['records']) == 5

    @pytest.mark.parametrize('query', ['limit=0', 'limit=x', 'before=-1', 'before=1.5'])
    def test_a_bad_parameter_is_400(self, query):
        handler = _handler(f'/run-records?{query}')
        handler.do_GET()
        assert handler._errors and handler._errors[0][0] == 400

    def test_one_record_still_served(self):
        handler = _handler('/run-records/run-3')
        handler.do_GET()
        assert _body(handler)['runId'] == 'run-3'
