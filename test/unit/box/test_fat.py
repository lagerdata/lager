# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``lager.util.fat``: one file in the root of a FAT16/FAT32 volume.

The fixtures are real volumes macOS formatted (``hdiutil create -fs "MS-DOS
FAT16|FAT32" -layout NONE``); the ``*_mac`` ones also hold files macOS wrote,
LAGERID.TXT among them, next to long names, a folder and macOS's own
``._*`` and ``.fseventsd`` entries. Where the platform's FAT checker
(``fsck_msdos``, ``fsck.fat``) is installed, every volume this module wrote
must pass it; on macOS the written file is also read back through the OS.
"""
import gzip
import os
import shutil
import struct
import subprocess
import sys

import pytest

from lager.util import fat

FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'fat')
ID_TEXT = b'lager-id 1\nbench 3f9a1c0b77e2\ndut 77aa01c3d2e4\n'


def _image(tmp_path, name):
    path = tmp_path / (name + '.img')
    with gzip.open(os.path.join(FIXTURES, name + '.img.gz'), 'rb') as src:
        path.write_bytes(src.read())
    return str(path)


def _fsck(path):
    """Run the platform's FAT checker read-only; skip when there is none."""
    for tool, args in (('fsck_msdos', ['-n']), ('fsck.fat', ['-n'])):
        exe = shutil.which(tool) or (f'/sbin/{tool}' if os.path.exists(f'/sbin/{tool}') else None)
        if exe:
            proc = subprocess.run([exe, *args, path], capture_output=True, text=True)
            return proc.returncode, proc.stdout + proc.stderr
    return None, ''


def _assert_clean(path):
    code, out = _fsck(path)
    if code is None:
        return
    assert code == 0, out
    assert 'FIXED' not in out.upper() and 'BAD' not in out.upper(), out


# --- reading ------------------------------------------------------------------

@pytest.mark.parametrize('name, expected', [
    ('f32_mac', ID_TEXT),
    ('f16_mac', b'lager-id 1\nbench 3f9a1c0b77e2\ndut none\n'),
])
def test_reads_a_file_macos_wrote(tmp_path, name, expected):
    with fat.FileVolume(_image(tmp_path, name)) as vol:
        assert fat.read_file(vol, 'LAGERID.TXT') == expected
        assert fat.read_file(vol, 'lagerid.txt') == expected


@pytest.mark.parametrize('name', ['f16', 'f32'])
def test_a_missing_file_says_so(tmp_path, name):
    with fat.FileVolume(_image(tmp_path, name)) as vol:
        with pytest.raises(fat.FatError) as err:
            fat.read_file(vol, 'LAGERID.TXT')
    assert err.value.code == 'no_file'


def test_layouts(tmp_path):
    with fat.FileVolume(_image(tmp_path, 'f16')) as vol:
        assert fat._layout(vol).kind == 'FAT16'
    with fat.FileVolume(_image(tmp_path, 'f32')) as vol:
        assert fat._layout(vol).kind == 'FAT32'


@pytest.mark.parametrize('stamp, words', [
    (b'EXFAT   ', 'exFAT'), (b'NTFS    ', 'NTFS')])
def test_other_file_systems_are_named(tmp_path, stamp, words):
    path = tmp_path / 'x.img'
    boot = bytearray(4096)
    boot[3:11] = stamp
    path.write_bytes(bytes(boot))
    with fat.FileVolume(str(path)) as vol:
        with pytest.raises(fat.FatError) as err:
            fat.read_file(vol, 'LAGERID.TXT')
    assert err.value.code == 'not_fat' and words in err.value.message


def test_no_file_system(tmp_path):
    path = tmp_path / 'zero.img'
    path.write_bytes(bytes(4096))
    with fat.FileVolume(str(path)) as vol:
        with pytest.raises(fat.FatError) as err:
            fat.read_file(vol, 'LAGERID.TXT')
    assert err.value.code == 'not_fat'


def test_fat12_is_refused(tmp_path):
    path = _image(tmp_path, 'f16')
    with open(path, 'r+b') as f:  # shrink the volume to FAT12 size
        f.seek(19)
        f.write(struct.pack('<H', 4000))
        f.seek(32)
        f.write(struct.pack('<I', 0))
    with fat.FileVolume(path) as vol:
        with pytest.raises(fat.FatError) as err:
            fat.read_file(vol, 'LAGERID.TXT')
    assert err.value.code == 'unsupported' and 'FAT12' in err.value.message


# --- writing ------------------------------------------------------------------

@pytest.mark.parametrize('name', ['f16', 'f32', 'f16_mac', 'f32_mac'])
def test_write_then_read_and_the_volume_stays_clean(tmp_path, name):
    path = _image(tmp_path, name)
    with fat.FileVolume(path, writable=True) as vol:
        fat.write_file(vol, 'LAGERID.TXT', ID_TEXT)
    with fat.FileVolume(path) as vol:
        assert fat.read_file(vol, 'LAGERID.TXT') == ID_TEXT
    _assert_clean(path)


@pytest.mark.parametrize('name', ['f16_mac', 'f32_mac'])
def test_a_shorter_rewrite_and_a_longer_one(tmp_path, name):
    path = _image(tmp_path, name)
    for text in (b'lager-id 1\n', ID_TEXT + b'# a comment line\n', ID_TEXT):
        with fat.FileVolume(path, writable=True) as vol:
            fat.write_file(vol, 'LAGERID.TXT', text)
        with fat.FileVolume(path) as vol:
            assert fat.read_file(vol, 'LAGERID.TXT') == text
    _assert_clean(path)


def test_other_files_are_untouched(tmp_path):
    path = _image(tmp_path, 'f32_mac')
    before = open(path, 'rb').read()
    with fat.FileVolume(path, writable=True) as vol:
        fat.write_file(vol, 'LAGERID.TXT', ID_TEXT.replace(b'77aa01c3d2e4', b'0123456789ab'))
    after = open(path, 'rb').read()
    changed = [i for i in range(0, len(before), 512) if before[i:i + 512] != after[i:i + 512]]
    # The file's data and its directory entry: a couple of sectors, nothing else.
    assert 1 <= len(changed) <= 3, changed


def test_a_new_file_on_fat32_keeps_the_free_count_right(tmp_path):
    path = _image(tmp_path, 'f32')
    with fat.FileVolume(path) as vol:
        lay = fat._layout(vol)
        free_before = struct.unpack('<I', vol.read(lay.fsinfo + 488, 4))[0]
    with fat.FileVolume(path, writable=True) as vol:
        fat.write_file(vol, 'LAGERID.TXT', ID_TEXT)
    with fat.FileVolume(path) as vol:
        assert struct.unpack('<I', vol.read(lay.fsinfo + 488, 4))[0] == free_before - 1
    _assert_clean(path)


def test_a_multi_cluster_file_is_trimmed_to_one(tmp_path):
    path = _image(tmp_path, 'f16')
    with fat.FileVolume(path, writable=True) as vol:
        fat.write_file(vol, 'LAGERID.TXT', ID_TEXT)
        lay = fat._layout(vol)
        off, entry = fat._find(vol, lay, fat._short_name('LAGERID.TXT'))
        first = struct.unpack_from('<H', entry, 26)[0]
        second = fat._free_cluster(vol, lay)
        fat._set_fat(vol, lay, first, second)          # make the file span two
        fat._set_fat(vol, lay, second, 0xFFFF)
        vol.write(off + 28, struct.pack('<I', lay.cluster + 10))
        vol.write(fat._cluster_offset(lay, second), b'x' * 10)
    with fat.FileVolume(path, writable=True) as vol:
        fat.write_file(vol, 'LAGERID.TXT', ID_TEXT)
        assert fat._fat_entry(vol, lay, second) == 0
        assert fat.read_file(vol, 'LAGERID.TXT') == ID_TEXT
    _assert_clean(path)


def test_a_file_bigger_than_a_cluster_is_refused(tmp_path):
    with fat.FileVolume(_image(tmp_path, 'f16'), writable=True) as vol:
        with pytest.raises(fat.FatError) as err:
            fat.write_file(vol, 'LAGERID.TXT', b'x' * 5000)
    assert err.value.code == 'unsupported'


@pytest.mark.parametrize('bad', ['LONGFILENAME.TXT', 'A.TEXT', 'dir/LAGERID.TXT', ''])
def test_only_plain_8_3_names(bad):
    with pytest.raises(ValueError):
        fat._short_name(bad)


@pytest.mark.skipif(sys.platform != 'darwin' or not shutil.which('hdiutil'),
                    reason='reads the volume back through macOS')
def test_macos_reads_what_was_written(tmp_path):
    path = _image(tmp_path, 'f32')
    with fat.FileVolume(path, writable=True) as vol:
        fat.write_file(vol, 'LAGERID.TXT', ID_TEXT)
    out = subprocess.run(['hdiutil', 'attach', '-readonly', '-nobrowse',
                          '-imagekey', 'diskimage-class=CRawDiskImage', path],
                         capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip('hdiutil could not attach: ' + out.stderr.strip())
    mount = [line.split('\t')[-1].strip() for line in out.stdout.splitlines()
             if '/Volumes/' in line][-1]
    try:
        with open(os.path.join(mount, 'LAGERID.TXT'), 'rb') as f:
            assert f.read() == ID_TEXT
    finally:
        subprocess.run(['hdiutil', 'detach', mount], capture_output=True)
