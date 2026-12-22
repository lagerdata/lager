# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The USB stick source of the ID net: the ID file, finding the stick, the adapter.

Linux is exercised end to end: a fake /sys/block describing the stick, and
a real FAT volume (the fixtures test_fat.py uses) standing in for its
partition's device node. macOS is exercised through ``ioreg`` output.
"""
import gzip
import os
import plistlib

import pytest

from lager import id_usb_hs, safety
from lager.nets import id_net

BENCH = '3f9a1c0b77e2'
DUT = '77aa01c3d2e4'
FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'fat')


def _usb_net(**params):
    p = {'source': 'usb', 'vid': '0781', 'pid': '5567'}
    p.update(params)
    return {'name': 'id', 'role': 'id', 'instrument': 'USB_Stick_ID', 'params': p}


# --- the ID file ----------------------------------------------------------------

def test_text_round_trip():
    text = id_net.encode_text(BENCH, None)
    assert text == 'lager-id 1\nbench 3f9a1c0b77e2\ndut none\n'
    assert id_net.decode_text(text) == {'bench': BENCH, 'dut': None}


def test_comments_blank_lines_and_case_are_fine():
    text = '# bench 7 in the lab\n\nlager-id 1\nbench 3F9A1C0B77E2\n  dut 77aa01c3d2e4  \n'
    assert id_net.decode_text(text) == {'bench': BENCH, 'dut': DUT}


@pytest.mark.parametrize('text, code', [
    ('', 'blank'),
    ('# only a comment\n', 'blank'),
    ('hello\n', 'foreign'),
    ('lager-id 2\nbench none\ndut none\n', 'unsupported'),
    ('lager-id 1\nbench none\n', 'corrupt'),
    ('lager-id 1\nbench none\ndut 1234\n', 'corrupt'),
    ('lager-id 1\nbench none\ndut none\ncolor blue\n', 'corrupt'),
    ('lager-id 1\nbench none\nbench none\ndut none\n', 'corrupt'),
])
def test_a_file_without_a_valid_id_is_never_read_as_one(text, code):
    with pytest.raises(id_net.IdError) as err:
        id_net.decode_text(text)
    assert err.value.code == code


@pytest.mark.parametrize('params', [{'vid': None}, {'pid': '55'}, {'vid': 'zzzz'}])
def test_the_stick_is_always_stated(params):
    with pytest.raises(id_net.IdError) as err:
        id_net.usb_net_info(_usb_net(**params))
    assert err.value.code == 'invalid'


def test_each_stick_has_its_own_lock():
    a = id_net.usb_net_info(_usb_net(serial='A1'))
    b = id_net.usb_net_info(_usb_net(serial='B2'))
    assert a['device_id'] != b['device_id']


# --- Linux: finding the stick and its file ------------------------------------------

def _plug(tmp_path, disk='sda', vid='0781', pid='5567', serial='4C530001', ro=False,
          parts=('1',), image='f32'):
    """A stick in a fake /sys/block, and its first partition as a FAT image in /dev."""
    sys_block = tmp_path / 'sys' / 'block'
    usb = tmp_path / 'sys' / 'devices' / ('usb-' + disk)
    scsi = usb / '1-1:1.0' / 'host0' / 'target0:0:0' / '0:0:0:0'
    scsi.mkdir(parents=True)
    (usb / 'idVendor').write_text(vid + '\n')
    (usb / 'idProduct').write_text(pid + '\n')
    (usb / 'serial').write_text(serial + '\n')
    block = sys_block / disk
    block.mkdir(parents=True)
    os.symlink(scsi, block / 'device')
    (block / 'ro').write_text('1\n' if ro else '0\n')
    dev = tmp_path / 'dev'
    dev.mkdir(exist_ok=True)
    for p in parts:
        (block / (disk + p)).mkdir()
    node = dev / (disk + parts[0] if parts else disk)
    with gzip.open(os.path.join(FIXTURES, image + '.img.gz'), 'rb') as src:
        node.write_bytes(src.read())
    return str(sys_block), str(dev)


@pytest.fixture
def linux(monkeypatch, tmp_path):
    monkeypatch.setattr(id_usb_hs.sys, 'platform', 'linux')
    monkeypatch.setattr(id_usb_hs, '_mounted', lambda nodes: [])

    def plug(**kw):
        sys_block, dev = _plug(tmp_path, **kw)
        monkeypatch.setattr(id_usb_hs, '_SYS_BLOCK', sys_block)
        monkeypatch.setattr(id_usb_hs, '_DEV', dev)
        return dev
    return plug


def _adapter(serial=''):
    return id_usb_hs.create_device({'vid': '0781', 'pid': '5567', 'serial': serial})


def test_linux_finds_the_stick_and_its_partition(linux, tmp_path):
    linux()
    sticks = id_usb_hs.linux_sticks('0781', '5567', id_usb_hs._SYS_BLOCK)
    assert sticks == [{'disk': 'sda', 'serial': '4C530001', 'ro': False, 'parts': ['sda1']}]
    assert id_usb_hs.linux_sticks('0781', '0001', id_usb_hs._SYS_BLOCK) == []


def test_linux_a_stick_with_no_id_file_reads_as_none(linux):
    linux()
    assert _adapter().read_id_file() is None


def test_linux_write_then_read(linux):
    linux()
    _adapter().write_id_file(id_net.encode_text(BENCH, DUT))
    assert id_net.decode_text(_adapter().read_id_file()) == {'bench': BENCH, 'dut': DUT}


def test_linux_reads_a_file_macos_wrote(linux):
    linux(image='f32_mac')
    assert id_net.decode_text(_adapter().read_id_file()) == {'bench': BENCH, 'dut': DUT}


def test_linux_a_stick_without_partitions(linux):
    linux(parts=())
    _adapter().write_id_file(id_net.encode_text(BENCH, None))
    assert id_net.decode_text(_adapter().read_id_file())['bench'] == BENCH


def test_linux_a_stick_that_is_not_plugged_in(linux):
    linux(vid='1234')
    with pytest.raises(id_usb_hs.StickError, match='not plugged into this Box'):
        _adapter().read_id_file()


def test_linux_the_serial_picks_the_stick(linux, tmp_path, monkeypatch):
    linux()
    sys_block, _dev = _plug(tmp_path, disk='sdb', serial='4C530002')
    with pytest.raises(id_usb_hs.StickError, match='give the ID net the serial'):
        _adapter().read_id_file()
    assert _adapter('4C530002').read_id_file() is None
    with pytest.raises(id_usb_hs.StickError, match='not plugged'):
        _adapter('NOPE').read_id_file()


def test_linux_a_write_protected_stick(linux):
    linux(ro=True)
    assert _adapter().read_id_file() is None  # reading is fine
    with pytest.raises(id_usb_hs.StickError, match='write-protected'):
        _adapter().write_id_file(id_net.encode_text(BENCH, DUT))


def test_linux_never_writes_a_mounted_stick(linux, monkeypatch):
    dev = linux()
    monkeypatch.setattr(id_usb_hs, '_mounted', lambda nodes: [os.path.join(dev, 'sda1')])
    with pytest.raises(id_usb_hs.StickError, match='is mounted'):
        _adapter().write_id_file(id_net.encode_text(BENCH, DUT))


def test_linux_an_exfat_stick_is_named(linux):
    dev = linux()
    node = os.path.join(dev, 'sda1')
    with open(node, 'r+b') as f:
        f.seek(3)
        f.write(b'EXFAT   ')
    with pytest.raises(id_usb_hs.StickError, match='exFAT'):
        _adapter().read_id_file()


@pytest.mark.skipif(os.geteuid() == 0, reason='root can open anything')
def test_linux_no_permission_says_how_to_grant_it(linux):
    dev = linux()
    os.chmod(os.path.join(dev, 'sda1'), 0)
    with pytest.raises(id_usb_hs.StickError) as err:
        _adapter().read_id_file()
    assert 'lager box-config udev add 0781:5567 --block' in err.value.message


# --- through the ID net -----------------------------------------------------------

@pytest.fixture
def stick(linux, monkeypatch):
    linux()

    def call(record, function, *args, timeout=None):
        info = id_net.usb_net_info(record)
        return getattr(id_usb_hs.create_device(info), function)(*args)
    monkeypatch.setattr(id_net, '_usb_call', call)


def test_id_net_on_a_stick(stick):
    with pytest.raises(id_net.IdError) as err:
        id_net.read(_usb_net())
    assert err.value.code == 'blank'
    id_net.write(_usb_net(), bench=BENCH)
    id_net.write(_usb_net(), dut=DUT)
    assert id_net.read(_usb_net()) == {'bench': BENCH, 'dut': DUT}


def test_a_file_that_is_not_an_id_is_kept_without_force(stick):
    _adapter().write_id_file('my shopping list\n')
    with pytest.raises(id_net.IdError) as err:
        id_net.write(_usb_net(), dut=DUT)
    assert err.value.code == 'foreign'
    assert _adapter().read_id_file() == 'my shopping list\n'
    id_net.write(_usb_net(), dut=DUT, force=True)
    assert id_net.read(_usb_net()) == {'bench': None, 'dut': DUT}


def test_writing_the_file_is_the_flash_action():
    assert safety.invoke_action('write_id_file') == 'flash'
    assert safety.invoke_action('read_id_file') is None


def test_a_mac_box_admits_the_adapter_and_only_its_public_calls():
    from lager.host import invoke_guard
    for function in ('read_id_file', 'write_id_file'):
        assert invoke_guard.check({'device': 'id_usb_hs', 'function': function}) is None
    assert invoke_guard.check({'device': 'id_usb_hs', 'function': '_norm'})


# --- macOS: finding the stick's volume ---------------------------------------------

def _ioreg(*devices):
    return plistlib.dumps(list(devices))


def _mac_stick(vid=0x0781, pid=0x5567, serial='4C530001', parts=('disk4s1',)):
    media = {'BSD Name': 'disk4', 'Whole': True, 'IORegistryEntryChildren': [
        {'BSD Name': p, 'Whole': False} for p in parts]}
    return {'idVendor': vid, 'idProduct': pid, 'USB Serial Number': serial,
            'IORegistryEntryChildren': [{'IORegistryEntryChildren': [media]}]}


def test_mac_finds_the_sticks_partitions():
    out = _ioreg(_mac_stick(), _mac_stick(pid=0x0001, parts=('disk5s1',)))
    assert id_usb_hs.mac_sticks('0781', '5567', out) == [
        {'serial': '4C530001', 'partitions': ['disk4s1']}]


def test_mac_reads_and_writes_on_the_mounted_volume(monkeypatch, tmp_path):
    monkeypatch.setattr(id_usb_hs.sys, 'platform', 'darwin')
    volume = tmp_path / 'Volumes' / 'STICK'
    volume.mkdir(parents=True)

    class Done:
        def __init__(self, stdout):
            self.stdout = stdout

    def run(argv, **kw):
        if argv[0] == 'ioreg':
            return Done(_ioreg(_mac_stick()))
        assert argv[:3] == ['diskutil', 'info', '-plist'] and argv[3] == 'disk4s1'
        return Done(plistlib.dumps({'MountPoint': str(volume)}))
    monkeypatch.setattr(id_usb_hs.subprocess, 'run', run)
    assert _adapter().read_id_file() is None
    _adapter().write_id_file(id_net.encode_text(BENCH, DUT))
    assert (volume / 'LAGERID.TXT').read_text() == id_net.encode_text(BENCH, DUT)
    assert id_net.decode_text(_adapter().read_id_file())['dut'] == DUT


def test_mac_an_unmounted_stick(monkeypatch):
    monkeypatch.setattr(id_usb_hs.sys, 'platform', 'darwin')

    class Done:
        def __init__(self, stdout):
            self.stdout = stdout
    monkeypatch.setattr(id_usb_hs.subprocess, 'run', lambda argv, **kw: Done(
        _ioreg(_mac_stick()) if argv[0] == 'ioreg' else plistlib.dumps({})))
    with pytest.raises(id_usb_hs.StickError, match='not mounted on the Mac'):
        _adapter().read_id_file()
