# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``identity`` in run records: the bench and DUT UIDs the box's ID net held."""

import json
import os

import jsonschema
import pytest

from lager.nets import id_net
from lager.nets.net import Net
from lager.python import run_record

BENCH = '3f9a1c0b77e2'
DUT = '77aa01c3d2e4'
_DOCS = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..', '..',
                                      'docs', 'reference'))


def _virtual(name='id', **params):
    return {'name': name, 'role': 'id', 'instrument': 'Virtual_ID',
            'params': {'source': 'virtual', **params}}


@pytest.fixture
def nets(monkeypatch):
    store = []
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: store))
    return store


def test_no_id_net(nets):
    assert run_record.read_identity() == {'net': None, 'benchUid': None, 'dutUid': None}


def test_both_uids(nets):
    nets.append(_virtual(bench_uid=BENCH, dut_uid=DUT))
    assert run_record.read_identity() == {'net': 'id', 'benchUid': BENCH, 'dutUid': DUT}


def test_a_uid_not_set(nets):
    nets.append(_virtual(bench_uid=BENCH))
    assert run_record.read_identity()['dutUid'] is None


def test_a_blank_eeprom_reads_as_not_set(nets, monkeypatch):
    nets.append(_virtual())

    def blank(record, timeout=None):
        raise id_net.IdError('blank', 'the EEPROM is blank')
    monkeypatch.setattr(id_net, 'read', blank)
    assert run_record.read_identity() == {'net': 'id', 'benchUid': None, 'dutUid': None}


@pytest.mark.parametrize('code', ['corrupt', 'foreign', 'unreadable', 'unsupported'])
def test_an_id_net_that_cannot_be_read_is_null(nets, monkeypatch, code):
    nets.append(_virtual())

    def fail(record, timeout=None):
        raise id_net.IdError(code, 'cannot')
    monkeypatch.setattr(id_net, 'read', fail)
    assert run_record.read_identity() is None


def test_the_read_is_bounded(nets, monkeypatch):
    nets.append(_virtual())
    seen = []

    def read(record, timeout=None):
        seen.append(timeout)
        return {'bench': BENCH, 'dut': DUT}
    monkeypatch.setattr(id_net, 'read', read)
    run_record.read_identity()
    assert seen == [run_record.IDENTITY_READ_TIMEOUT_S] and seen[0] <= 3


def test_several_id_nets_name_no_bench(nets):
    nets += [_virtual('id', bench_uid=BENCH), _virtual('id2', bench_uid='0123456789ab')]
    assert run_record.read_identity() is None


def test_it_never_raises(monkeypatch):
    def boom(cls):
        raise OSError('saved nets unreadable')
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(boom))
    assert run_record.read_identity() is None


@pytest.mark.parametrize('identity', [
    {'net': 'id', 'benchUid': BENCH, 'dutUid': DUT},
    {'net': None, 'benchUid': None, 'dutUid': None},
    None,
    'absent',
])
def test_the_schema_takes_every_shape(identity):
    with open(os.path.join(_DOCS, 'run-record.v1.schema.json')) as f:
        schema = json.load(f)
    with open(os.path.join(_DOCS, 'run-record.v1.example.json')) as f:
        example = json.load(f)
    if identity == 'absent':
        example.pop('identity', None)
    else:
        example['identity'] = identity
    jsonschema.Draft202012Validator(schema).validate(example)


def test_the_schema_refuses_a_malformed_uid():
    with open(os.path.join(_DOCS, 'run-record.v1.schema.json')) as f:
        schema = json.load(f)
    with open(os.path.join(_DOCS, 'run-record.v1.example.json')) as f:
        example = json.load(f)
    example['identity'] = {'net': 'id', 'benchUid': 'BENCH', 'dutUid': None}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(example)


def test_a_new_record_carries_it(monkeypatch, tmp_path):
    import io
    monkeypatch.setattr(run_record, 'read_identity',
                        lambda: {'net': 'id', 'benchUid': BENCH, 'dutUid': DUT})
    etc, host = tmp_path / 'etc', tmp_path / 'host'
    etc.mkdir()
    host.mkdir()
    (etc / 'version').write_text('0.71.0|0.71.0\n')
    (etc / 'saved_nets.json').write_text('[]')
    (host / 'hostname').write_text('bench\n')
    monkeypatch.setenv(run_record.OUTPUT_ROOT_ENV, str(tmp_path / 'out' / 'runs'))
    from lager.binaries import store
    monkeypatch.setattr(store, 'ALLOWED_DOWNLOAD_ROOTS', (str(tmp_path / 'out'),))
    rec = run_record.RunRecorder.begin(
        'run-id-1', script_file=io.BytesIO(b'print(1)\n'), script_name='t.py',
        root=str(tmp_path / 'records'), etc=str(etc), host_etc=str(host),
        sys_devices='/nonexistent')
    rec.finalize(0)
    with open(tmp_path / 'records' / 'final' / 'run-id-1.json') as f:
        final = json.load(f)
    assert final['identity'] == {'net': 'id', 'benchUid': BENCH, 'dutUid': DUT}
    with open(os.path.join(_DOCS, 'run-record.v1.schema.json')) as f:
        jsonschema.Draft202012Validator(json.load(f)).validate(final)
