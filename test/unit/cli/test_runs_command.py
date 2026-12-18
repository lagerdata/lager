# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""`lager runs list|show|download`: the run records a box keeps.

All three only read the box. `list` pages newest first, `show` prints one
record, `download` brings a record back with its outputs, as `lager python
--download` does. A box that predates the listing gets "update the box"
(exit 9); a run the box does not have is exit 3.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

import pytest
from click.testing import CliRunner

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, '..', '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from cli import box_storage, output  # noqa: E402
from cli import run_record as crr  # noqa: E402
from cli.agent.safety import classify  # noqa: E402
from cli.commands.development.runs import runs  # noqa: E402


def sha(data):
    return hashlib.sha256(data).hexdigest()


class FakeJSON:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeDownload:
    def __init__(self, content):
        self.status_code = 200 if content is not None else 404
        self.content = content or b''
        self.text = ''

    def json(self):
        return {'error': 'File not found'}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


ENTRY = {'runId': 'r2', 'boxSequence': 2, 'startedAt': '2026-12-18T00:00:02.000000Z',
         'finishedAt': '2026-12-18T00:00:09.000000Z', 'exit': {'code': 1, 'reason': 'exited'},
         'entrypoint': '.', 'runner': 'pytest',
         'resultsSummary': {'passed': 3, 'failed': 1, 'error': 0, 'total': 4},
         'firmware': None, 'labels': {}}


class FakeSession:
    def __init__(self, list_status=200, record_status=200, files=None, outputs=None):
        self.list_status = list_status
        self.record_status = record_status
        self.files = files or {}          # what the box still has
        self.outputs = outputs or {}      # what the record lists
        self.listed = []

    def list_run_records(self, box, limit=None, before=None):
        self.listed.append((limit, before))
        return FakeJSON(self.list_status, {'records': [ENTRY], 'next': 1, 'keep': 500})

    def get_run_record(self, box, run_id):
        return FakeJSON(self.record_status, {
            'runId': run_id, 'boxSequence': 2, 'startedAt': ENTRY['startedAt'],
            'finishedAt': ENTRY['finishedAt'], 'exit': ENTRY['exit'],
            'code': {'entrypoint': '.', 'runner': 'pytest'},
            'dutState': {'firmware': [{'net': 'debug1', 'state': 'flashed',
                                       'fileName': 'app.hex', 'sha256': 'c' * 64}]},
            'results': [{'nodeid': 't.py::test_a', 'outcome': 'failed', 'errorKind': 'bench',
                         'message': 'supply did not answer'}],
            'resultsSummary': ENTRY['resultsSummary'],
            'outputs': [{'name': f'/tmp/lager-output/runs/{run_id}/{k}', 'sha256': sha(v)}
                        for k, v in self.outputs.items()],
            'log': {},
        })

    def download_file(self, box, name):
        return FakeDownload(self.files.get(name.rsplit('/', 1)[-1]))


class FakeObj:
    debug = False

    def __init__(self, session):
        self.session = session

    def get_session_for_box(self, box, box_name=None):
        return self.session


@pytest.fixture(autouse=True)
def _box(monkeypatch):
    monkeypatch.setattr(box_storage, 'resolve_and_validate_box_with_name',
                        lambda ctx, box, **kw: ('10.0.0.5', box or 'bench'))
    output.reset_mode()
    yield
    output.reset_mode()


def invoke(session, args):
    return CliRunner().invoke(runs, args, obj=FakeObj(session), catch_exceptions=False)


def test_every_subcommand_is_read():
    for path in ('runs', 'runs list', 'runs show', 'runs download'):
        assert classify(path) == 'read'


def test_list_table_and_next_page_hint():
    session = FakeSession()
    result = invoke(session, ['list', '--box', 'bench', '--limit', '5', '--before', '9'])
    assert result.exit_code == 0, result.output
    assert session.listed == [(5, 9)]
    assert 'r2' in result.output and '3/4 passed, 1 failed' in result.output
    assert 'lager runs list --box bench --before 1' in result.output


def test_list_json():
    result = invoke(FakeSession(), ['list', '--json'])
    body = json.loads(result.output)
    assert body == {'box': 'bench', 'records': [ENTRY], 'next': 1, 'keep': 500}


def test_list_on_an_old_box_says_update():
    result = CliRunner().invoke(runs, ['list'], obj=FakeObj(FakeSession(list_status=404)))
    assert result.exit_code == 9
    assert 'lager update --box bench' in result.output


def test_show_summarizes_the_record():
    result = invoke(FakeSession(), ['show', 'r2'])
    assert result.exit_code == 0, result.output
    text = result.output
    assert 'Exit:     1 (exited)' in text
    assert 'debug1: flashed app.hex cccccccccccc' in text
    assert '3 passed, 1 failed' in text
    assert 't.py::test_a [bench]' in text and 'supply did not answer' in text


def test_show_json_is_the_whole_record():
    body = json.loads(invoke(FakeSession(), ['show', 'r2', '--json']).output)
    assert body['runId'] == 'r2' and body['results'][0]['errorKind'] == 'bench'


def test_show_a_run_the_box_does_not_have_is_not_found():
    result = CliRunner().invoke(runs, ['show', 'nope'], obj=FakeObj(FakeSession(record_status=404)))
    assert result.exit_code == 3
    assert 'lager runs list' in result.output


def test_download_brings_back_the_outputs_and_the_record(tmp_path):
    session = FakeSession(outputs={'a.csv': b'1,2\n', 'b.png': b'png'},
                          files={'a.csv': b'1,2\n', 'b.png': b'png'})
    result = invoke(session, ['download', 'r2', '--dest', str(tmp_path), '--json'])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output.strip().splitlines()[-1])
    folder = tmp_path / 'r2'
    assert (folder / 'a.csv').read_bytes() == b'1,2\n'
    assert (folder / f'r2{crr.RECORD_SUFFIX}').exists()
    assert body['missing'] == [] and body['problems'] == []
    assert len(body['downloaded']) == 2


def test_download_reports_pruned_outputs_without_failing(tmp_path):
    session = FakeSession(outputs={'a.csv': b'1,2\n', 'gone.bin': b'x'},
                          files={'a.csv': b'1,2\n'})
    result = invoke(session, ['download', 'r2', '--dest', str(tmp_path)])
    assert result.exit_code == 0
    assert '1 file(s) the record lists are no longer on the box' in result.output
    assert (tmp_path / 'r2' / f'r2{crr.RECORD_SUFFIX}').exists()
