# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The EEPROM source of the ID net: the record, the wiring, the adapter, the policy."""

import pytest
from flask import Flask

from lager import id_eeprom_hs, policy, safety
from lager.http_handlers import id_handler
from lager.nets import id_net
from lager.nets.net import Net

BENCH = '3f9a1c0b77e2'
DUT = '77aa01c3d2e4'
T7_ADDR = 'USB0::0x0CD5::0x0007::470012345::INSTR'
FTDI_ADDR = 'USB0::0x0403::0x6011::FT1::INSTR'


def _eeprom_net(adapter='LabJack_T7', address=T7_ADDR, **params):
    p = {'source': 'eeprom', 'adapter': adapter, 'chip_address': 0x50}
    if adapter.startswith('LabJack'):
        p.update(sda_pin=4, scl_pin=5)
    p.update(params)
    return {'name': 'id', 'role': 'id', 'instrument': 'EEPROM_24C02',
            'address': address, 'params': p}


class Fake24C02:
    """A 24C02 on the end of an I2C driver: 256 bytes, 8-byte pages that wrap."""

    def __init__(self, data=None, chip=0x50, write_protected=False):
        self.mem = bytearray(data if data is not None else b'\xff' * 256)
        self.chip = chip
        self.write_protected = write_protected
        self.transactions = []
        self.closed = 0

    def _check(self, address):
        if address != self.chip:
            raise RuntimeError('No ACK from 0x%02x' % address)

    def write(self, address, data):
        self._check(address)
        self.transactions.append(('write', len(data)))
        offset, payload = data[0], data[1:]
        assert len(payload) <= 8
        page = offset & ~7
        if not self.write_protected:
            for i, b in enumerate(payload):
                self.mem[page + ((offset - page + i) % 8)] = b

    def write_read(self, address, data, n):
        self._check(address)
        self.transactions.append(('write_read', n))
        offset = data[0]
        return list(self.mem[offset:offset + n])

    def close(self):
        self.closed += 1


@pytest.fixture
def chip(monkeypatch):
    """A fake chip every EEPROM call reaches through id_eeprom_hs, in process."""
    fake = Fake24C02()
    from lager.protocols.i2c import dispatcher
    monkeypatch.setattr(dispatcher, '_make_driver', lambda rec, overrides=None: fake)
    monkeypatch.setattr(id_eeprom_hs.time, 'sleep', lambda s: None)
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: []))

    def call(record, function, *args, timeout=None):
        adapter = id_eeprom_hs.create_device({
            'eeprom': id_net.eeprom_driver_record(record),
            'chip_address': record['params']['chip_address']})
        return getattr(adapter, function)(*args)
    monkeypatch.setattr(id_net, '_eeprom_call', call)
    return fake


# --- the record --------------------------------------------------------------

def test_crc16_check_value():
    assert id_net.crc16(b'123456789') == 0x29B1


def test_record_round_trip():
    rec = id_net.encode_record(BENCH, DUT)
    assert len(rec) == id_net.RECORD_BYTES == 20
    assert rec[:4] == b'LGID' and rec[4] == 1
    assert id_net.decode_record(rec) == {'bench': BENCH, 'dut': DUT}
    assert id_net.decode_record(id_net.encode_record(None, DUT)) == {'bench': None, 'dut': DUT}


@pytest.mark.parametrize('data, code', [
    (b'\xff' * 20, 'blank'),
    (bytes(20), 'blank'),
    (b'hello world, eeprom!', 'foreign'),
    (b'LGID\x02' + bytes(15), 'unsupported'),
    (b'LGID\x01' + bytes(13) + b'\x00\x00', 'corrupt'),
    (b'LGID', 'unreadable'),
])
def test_a_chip_without_a_valid_id_is_never_read_as_one(data, code):
    with pytest.raises(id_net.IdError) as err:
        id_net.decode_record(data)
    assert err.value.code == code


def test_one_flipped_bit_is_caught():
    rec = bytearray(id_net.encode_record(BENCH, DUT))
    rec[8] ^= 0x01
    with pytest.raises(id_net.IdError) as err:
        id_net.decode_record(bytes(rec))
    assert err.value.code == 'corrupt'


# --- the wiring --------------------------------------------------------------

def test_driver_record_for_a_labjack():
    rec = id_net.eeprom_driver_record(_eeprom_net())
    assert rec == {'name': 'id', 'role': 'i2c', 'instrument': 'LabJack_T7',
                   'address': T7_ADDR, 'pin': '', 'params': {'sda_pin': 4, 'scl_pin': 5}}


@pytest.mark.parametrize('net, missing', [
    (_eeprom_net(sda_pin=None), 'sda_pin'),
    (_eeprom_net('FTDI_FT4232H', FTDI_ADDR), 'interface'),
    (_eeprom_net(chip_address=None), 'chip_address'),
])
def test_wiring_is_always_stated(net, missing):
    with pytest.raises(id_net.IdError) as err:
        id_net.eeprom_driver_record(net)
    assert err.value.code == 'invalid' and missing in err.value.message


def test_a_chip_address_outside_the_24c02_range_is_refused():
    with pytest.raises(id_net.IdError, match='0x50-0x57'):
        id_net.eeprom_driver_record(_eeprom_net(chip_address=0x68))


def test_an_adapter_i2c_nets_do_not_use_is_refused():
    with pytest.raises(id_net.IdError, match='not one an EEPROM ID can use'):
        id_net.eeprom_driver_record(_eeprom_net('Rigol_DP832'))


# --- reading and writing through the adapter ------------------------------------

def test_write_then_read(chip):
    id_net.write(_eeprom_net(), bench=BENCH, dut=DUT)
    assert id_net.read(_eeprom_net()) == {'bench': BENCH, 'dut': DUT}
    assert bytes(chip.mem[20:]) == b'\xff' * 236  # nothing past the record


def test_reads_stay_under_every_adapters_limit(chip):
    chip.mem[:20] = id_net.encode_record(BENCH, DUT)
    id_net.read(_eeprom_net())
    assert all(n <= 16 for kind, n in chip.transactions if kind == 'write_read')


def test_writes_are_whole_pages_or_less(chip):
    id_net.write(_eeprom_net(), bench=BENCH)
    writes = [n for kind, n in chip.transactions if kind == 'write']
    assert writes == [9, 9, 5]  # word address + 8, 8 and 4 bytes


def test_a_write_keeps_the_other_uid(chip):
    chip.mem[:20] = id_net.encode_record(BENCH, DUT)
    id_net.write(_eeprom_net(), dut='0123456789ab')
    assert id_net.read(_eeprom_net()) == {'bench': BENCH, 'dut': '0123456789ab'}


def test_a_blank_chip_reads_as_blank_and_takes_a_write(chip):
    with pytest.raises(id_net.IdError) as err:
        id_net.read(_eeprom_net())
    assert err.value.code == 'blank'
    id_net.write(_eeprom_net(), dut=DUT)
    assert id_net.read(_eeprom_net()) == {'bench': None, 'dut': DUT}


def test_a_chip_holding_something_else_is_not_overwritten_without_force(chip):
    chip.mem[:20] = b'calibration table v3'
    with pytest.raises(id_net.IdError) as err:
        id_net.write(_eeprom_net(), dut=DUT)
    assert err.value.code == 'foreign' and '--force' in err.value.message
    assert bytes(chip.mem[:20]) == b'calibration table v3'
    id_net.write(_eeprom_net(), dut=DUT, force=True)
    assert id_net.read(_eeprom_net()) == {'bench': None, 'dut': DUT}


def test_a_write_protected_chip_is_reported(chip):
    chip.write_protected = True
    with pytest.raises(RuntimeError, match='write-protect'):
        id_net.write(_eeprom_net(), dut=DUT)


def test_a_chip_that_does_not_answer_is_unreadable(monkeypatch):
    from lager.nets import device

    class Down:
        def __init__(self, *a, **k):
            pass

        def invoke(self, *a, **k):
            raise device.DeviceError({'error': 'No ACK from 0x50'})
    monkeypatch.setattr(device, 'Device', Down)
    with pytest.raises(id_net.IdError) as err:
        id_net.read(_eeprom_net())
    assert err.value.code == 'unreadable'
    assert 'LabJack_T7' in err.value.message and 'chip 0x50' in err.value.message


def test_the_call_takes_the_adapters_i2c_lock(monkeypatch):
    from lager.nets import device
    from lager.nets.device_identity import physical_device_id
    seen = {}

    class Record:
        def __init__(self, name, net_info, timeout=None):
            seen['name'], seen['info'] = name, net_info

        def invoke(self, function, *args):
            return list(id_net.encode_record(BENCH, DUT))
    monkeypatch.setattr(device, 'Device', Record)
    assert id_net.read(_eeprom_net())['bench'] == BENCH
    assert seen['name'] == 'id_eeprom_hs'
    i2c_net = {'role': 'i2c', 'instrument': 'LabJack_T7', 'address': T7_ADDR,
               'params': {'sda_pin': 6, 'scl_pin': 7}}
    assert seen['info']['device_id'] == physical_device_id('i2c', 'LabJack_T7', i2c_net)


# --- sharing an FTDI or Aardvark with i2c nets ---------------------------------

def test_an_i2c_net_holding_the_same_ftdi_channel_is_released(monkeypatch):
    from lager.protocols.i2c import dispatcher
    held, other_channel, labjack = Fake24C02(), Fake24C02(), Fake24C02()
    monkeypatch.setattr(dispatcher, '_driver_cache',
                        {'bus': held, 'bus_b': other_channel, 'lj': labjack})
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: [
        {'name': 'bus', 'role': 'i2c', 'address': FTDI_ADDR, 'params': {'interface': 'A'}},
        {'name': 'bus_b', 'role': 'i2c', 'address': FTDI_ADDR, 'params': {'interface': 'B'}},
        {'name': 'lj', 'role': 'i2c', 'address': T7_ADDR},
    ]))
    chip = Fake24C02(id_net.encode_record(BENCH, DUT) + b'\xff' * 236)
    monkeypatch.setattr(dispatcher, '_make_driver', lambda rec, overrides=None: chip)
    adapter = id_eeprom_hs.create_device({
        'eeprom': id_net.eeprom_driver_record(
            _eeprom_net('FTDI_FT4232H', FTDI_ADDR, interface='A')),
        'chip_address': 0x50})
    adapter.read_id_record()
    assert held.closed == 1 and 'bus' not in dispatcher._driver_cache
    assert 'bus_b' in dispatcher._driver_cache and other_channel.closed == 0
    assert 'lj' in dispatcher._driver_cache
    assert chip.closed == 1  # the EEPROM's own driver is not left holding the FTDI


def test_a_labjack_is_shared_and_never_released(chip):
    adapter = id_eeprom_hs.create_device({
        'eeprom': id_net.eeprom_driver_record(_eeprom_net()), 'chip_address': 0x50})
    chip.mem[:20] = id_net.encode_record(BENCH, DUT)
    adapter.read_id_record()
    assert chip.closed == 0


# --- the policy --------------------------------------------------------------

def test_writing_the_record_is_the_flash_action_and_reading_is_free():
    assert safety.invoke_action('write_id_record') == 'flash'
    assert safety.invoke_action('read_id_record') is None


def test_put_id_with_force_overwrites_a_foreign_chip(chip, monkeypatch):
    store = {'nets': [_eeprom_net()]}
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: store['nets']))
    monkeypatch.setattr(Net, 'save_local_nets',
                        classmethod(lambda cls, nets: store.update(nets=nets)))
    monkeypatch.setattr(policy, 'load', lambda now=None: policy.EffectivePolicy())
    app = Flask(__name__)
    id_handler.register_id_routes(app)
    client = app.test_client()
    chip.mem[:20] = b'calibration table v3'
    resp = client.put('/id', json={'dut': DUT})
    assert resp.status_code == 409 and resp.get_json()['code'] == 'foreign'
    resp = client.put('/id', json={'dut': DUT, 'force': True})
    assert resp.status_code == 200, resp.get_json()
    assert client.get('/id').get_json()['dut'] == DUT


def test_a_mac_box_admits_the_adapter_and_only_its_public_calls():
    from lager.host import invoke_guard
    for function in ('read_id_record', 'write_id_record'):
        assert invoke_guard.check({'device': 'id_eeprom_hs', 'function': function}) is None
    assert invoke_guard.check({'device': 'id_eeprom_hs', 'function': '_open'})
