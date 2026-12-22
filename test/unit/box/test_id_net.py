# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The ID net: its UIDs, the virtual source, ``GET/PUT /id`` and Net.get."""

import pytest
from flask import Flask

from lager import policy, safety
from lager.http_handlers import id_handler
from lager.nets import id_net
from lager.nets.constants import NetType
from lager.nets.net import Net

BENCH = '3f9a1c0b77e2'
DUT = '77aa01c3d2e4'


def _virtual(name='id', bench=BENCH, dut=DUT):
    params = {'source': 'virtual'}
    if bench:
        params['bench_uid'] = bench
    if dut:
        params['dut_uid'] = dut
    return {'name': name, 'role': 'id', 'instrument': 'Virtual_ID', 'params': params}


class FakeNetsCache:
    def __init__(self, records):
        self._records = list(records)

    def get_nets(self):
        return list(self._records)

    def find_by_name(self, name):
        return next((r for r in self._records if r.get('name') == name), None)


@pytest.fixture
def box(monkeypatch):
    """A Flask app with the /id routes over an in-memory saved-nets file."""
    store = {'nets': []}
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: store['nets']))

    def save(cls, nets):
        store['nets'] = [dict(n) for n in nets]
    monkeypatch.setattr(Net, 'save_local_nets', classmethod(save))
    monkeypatch.setattr(policy, 'load', lambda now=None: policy.EffectivePolicy())
    monkeypatch.setattr(safety, 'get_nets_cache', lambda: FakeNetsCache(store['nets']))
    app = Flask(__name__)
    id_handler.register_id_routes(app)
    return app.test_client(), store


# --- UIDs -------------------------------------------------------------------

@pytest.mark.parametrize('value, expected', [
    (BENCH, BENCH), ('3F9A1C0B77E2', BENCH), ('  3f9a1c0b77e2 ', BENCH), (None, None)])
def test_uid_normal_form(value, expected):
    assert id_net.normalize_uid(value) == expected


@pytest.mark.parametrize('value', ['', '3f9a1c0b77e', '3f9a1c0b77e2a', 'zz9a1c0b77e2', 12])
def test_a_malformed_uid_is_refused(value):
    with pytest.raises(id_net.IdError) as err:
        id_net.normalize_uid(value)
    assert err.value.code == 'invalid'


# --- the virtual source ----------------------------------------------------

def test_virtual_read():
    assert id_net.read(_virtual()) == {'bench': BENCH, 'dut': DUT}
    assert id_net.read(_virtual(bench=None, dut=None)) == {'bench': None, 'dut': None}


def test_virtual_write_changes_only_what_is_given():
    rec = id_net.write(_virtual(), dut='0123456789ab')
    assert id_net.read(rec) == {'bench': BENCH, 'dut': '0123456789ab'}
    rec = id_net.write(rec, bench=None)
    assert id_net.read(rec) == {'bench': None, 'dut': '0123456789ab'}


def test_a_stored_uid_that_is_malformed_is_not_read_as_one():
    rec = _virtual()
    rec['params']['dut_uid'] = 'not-a-uid'
    with pytest.raises(id_net.IdError) as err:
        id_net.read(rec)
    assert err.value.code == 'invalid'


def test_an_unknown_source_is_invalid():
    rec = _virtual()
    rec['params']['source'] = 'floppy'
    with pytest.raises(id_net.IdError) as err:
        id_net.read(rec)
    assert err.value.code == 'invalid'


def test_a_record_with_no_source_is_invalid():
    rec = _virtual()
    del rec['params']['source']
    with pytest.raises(id_net.IdError) as err:
        id_net.read(rec)
    assert err.value.code == 'invalid'


# --- Net.get ---------------------------------------------------------------

def test_net_get_returns_a_read_only_id_net(monkeypatch):
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: [_virtual()]))
    ident = Net.get('id', NetType.Id)
    assert isinstance(ident, id_net.IdNet)
    assert ident.read() == {'bench': BENCH, 'dut': DUT}
    assert ident.bench_uid == BENCH and ident.dut_uid == DUT
    assert ident.source == 'virtual'
    assert not hasattr(ident, 'write')


def test_id_is_appended_to_the_net_types():
    assert NetType.from_role('id') is NetType.Id
    assert list(NetType)[-1] is NetType.Id


# --- GET /id ---------------------------------------------------------------

def test_get_reads_both_uids(box):
    client, store = box
    store['nets'] = [_virtual()]
    body = client.get('/id').get_json()
    assert body == {'success': True, 'net': 'id', 'source': 'virtual',
                    'bench': BENCH, 'dut': DUT}


def test_get_with_no_id_net(box):
    client, _ = box
    resp = client.get('/id')
    assert resp.status_code == 404
    assert resp.get_json()['code'] == 'no_id_net'


def test_get_with_two_id_nets_names_them(box):
    client, store = box
    store['nets'] = [_virtual('id'), _virtual('id2')]
    resp = client.get('/id')
    assert resp.status_code == 409
    assert resp.get_json()['nets'] == ['id', 'id2']


def test_get_reports_a_store_it_cannot_read(box, monkeypatch):
    client, store = box
    rec = _virtual()
    rec['params'].update(source='usb', vid='0781', pid='5567')
    store['nets'] = [rec]

    def unreachable(record, function, *args, timeout=None):
        raise id_net.IdError('unreadable', 'the USB stick 0781:5567 is not plugged in')
    monkeypatch.setattr(id_net, '_usb_call', unreachable)
    resp = client.get('/id')
    assert resp.status_code == 502
    assert resp.get_json()['code'] == 'unreadable'


# --- PUT /id ---------------------------------------------------------------

def test_put_sets_the_dut_and_keeps_the_bench(box):
    client, store = box
    store['nets'] = [_virtual(), {'name': 'vdd', 'role': 'power-supply',
                                  'instrument': 'Rigol_DP832'}]
    resp = client.put('/id', json={'dut': '0123456789AB'})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['dut'] == '0123456789ab'
    saved = next(n for n in store['nets'] if n['name'] == 'id')
    assert saved['params'] == {'source': 'virtual', 'bench_uid': BENCH,
                               'dut_uid': '0123456789ab'}
    assert any(n['name'] == 'vdd' for n in store['nets'])


def test_put_null_clears(box):
    client, store = box
    store['nets'] = [_virtual()]
    assert client.put('/id', json={'bench': None}).get_json()['bench'] is None


@pytest.mark.parametrize('body', [{}, [], {'bench': 'nope'}, {'dut': DUT, 'extra': 1}])
def test_put_refuses_a_bad_body(box, body):
    client, store = box
    store['nets'] = [_virtual()]
    resp = client.put('/id', json=body)
    assert resp.status_code == 400
    assert id_net.read(store['nets'][0]) == {'bench': BENCH, 'dut': DUT}


def test_put_needs_the_flash_permission_under_a_policy(box, monkeypatch):
    client, store = box
    store['nets'] = [_virtual()]
    eff = policy.EffectivePolicy(state='active', mode='envelope', policy_hash='sha256:t',
                                 protected=frozenset(), nets={'id': ['read']},
                                 bindings={}, python={})
    monkeypatch.setattr(policy, 'load', lambda now=None: eff)
    resp = client.put('/id', json={'dut': '0123456789ab'})
    assert resp.status_code == 403
    assert id_net.read(store['nets'][0])['dut'] == DUT

    granted = policy.EffectivePolicy(state='active', mode='envelope', policy_hash='sha256:t',
                                     protected=frozenset(), nets={'id': ['flash']},
                                     bindings={}, python={})
    monkeypatch.setattr(policy, 'load', lambda now=None: granted)
    assert client.put('/id', json={'dut': '0123456789ab'}).status_code == 200


def test_reading_needs_no_permission_under_a_policy(box, monkeypatch):
    client, store = box
    store['nets'] = [_virtual()]
    eff = policy.EffectivePolicy(state='active', mode='envelope', policy_hash='sha256:t',
                                 protected=frozenset(), nets={}, bindings={}, python={})
    monkeypatch.setattr(policy, 'load', lambda now=None: eff)
    assert client.get('/id').status_code == 200
