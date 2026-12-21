# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
The image lager last wrote to each debug net's target.

Every flash or erase that goes through lager -- ``lager debug NET flash``,
``erase``, or a box script's ``DebugNet.flash()`` / ``erase()`` -- updates
one entry per debug net in ``/etc/lager/dut_images.json``. ``lager debug NET
status`` and every run record (``dutState.firmware``) read it, so a test
result names the firmware it ran against.

An entry::

    {
      "net": "debug1",
      "state": "flashed",          # flashed | erased | modified
      "sha256": "...",             # of the bytes the box programmed
      "fileName": "app.hex",
      "format": "hex",             # hex | elf | bin
      "bytes": 123456,
      "address": null,             # load address of a .bin
      "flashedAt": "2026-...Z",
      "version": "1.4.2",          # client-supplied, optional
      "verified": true,            # the programmer's read-back compare
      "source": "cli",             # cli | script
      "runId": null,               # the lager python run that flashed it
      "updatedAt": "2026-...Z",
      "note": "last written by lager"
    }

What the record does and does not say:

* It is what lager last wrote. A flash done with another tool, or a target
  swapped on the bench, is invisible to it.
* A full erase sets ``state`` to ``erased`` and clears the image fields. An
  erase of a range sets ``modified``: the image fields stay but no longer
  describe the whole of flash.
* Losing power does not change it: flash keeps its contents.
* ``sha256`` is the image's identity: the hash of the exact file that was
  flashed, so ``sha256sum`` on a build output finds it. No repository state
  is recorded, because the checkout at flash time need not be the one the
  image was built from.
* It identifies; it does not attest. A box script runs as the same user as
  the debug service and could rewrite the file.

Reading or writing it never fails the flash that triggered it: errors are
logged and the operation goes on.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DEFAULT_PATH = '/etc/lager/dut_images.json'
PATH_ENV = 'LAGER_DUT_IMAGES_FILE'
RUN_ID_ENV = 'LAGER_RUN_ID'

STATE_FLASHED = 'flashed'
STATE_ERASED = 'erased'
STATE_MODIFIED = 'modified'

SOURCE_CLI = 'cli'
SOURCE_SCRIPT = 'script'

NOTE = 'last written by lager'

MAX_TEXT = 256
_IMAGE_FIELDS = ('sha256', 'fileName', 'format', 'bytes', 'address',
                 'flashedAt', 'version', 'verified')
# Fields an older entry may carry that the record no longer has. Dropped on
# every read and write, so no reply or run record shows them.
_RETIRED_FIELDS = ('git',)


def store_path():
    return os.environ.get(PATH_ENV) or DEFAULT_PATH


def _now():
    """UTC with microseconds, the run record's timestamp format."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def sha256_file(path):
    digest = hashlib.sha256()
    size = 0
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _text(value, limit=MAX_TEXT):
    if value is None:
        return None
    value = str(value).strip()
    return value[:limit] or None


def _current(entry):
    """``entry`` without retired fields."""
    if not isinstance(entry, dict):
        return entry
    return {k: v for k, v in entry.items() if k not in _RETIRED_FIELDS}


def _read_raw(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning('dut image record %s unreadable, treating as empty: %s', path, exc)
        return {}
    nets = data.get('nets') if isinstance(data, dict) else None
    if not isinstance(nets, dict):
        return {}
    return {name: _current(entry) for name, entry in nets.items()}


@contextlib.contextmanager
def _locked(path):
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    with open(path + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _write(path, nets):
    directory = os.path.dirname(path) or '.'
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.dut_images.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'schema': 'lager.dut-images/v1', 'nets': nets}, f,
                      indent=2, sort_keys=True)
            f.write('\n')
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _update(net, change, path=None):
    """Apply ``change(entry_or_None) -> entry`` to ``net`` under the lock.

    Returns the new entry, or None if the store could not be written.
    """
    if not net:
        return None
    path = path or store_path()
    try:
        with _locked(path):
            nets = _read_raw(path)
            entry = change(nets.get(net))
            nets[net] = entry
            _write(path, nets)
            return entry
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning('could not record the image for debug net %s: %s', net, exc)
        return None


def record_flash(net, *, sha256, size, file_name=None, fmt=None, address=None,
                 version=None, verified=None, source=SOURCE_CLI,
                 run_id=None, path=None):
    """Record that ``net``'s target now holds this image. Returns the entry."""
    now = _now()

    def change(_old):
        return {
            'net': net,
            'state': STATE_FLASHED,
            'sha256': sha256,
            'fileName': _text(os.path.basename(file_name)) if file_name else None,
            'format': _text(fmt, 8),
            'bytes': size,
            'address': address,
            'flashedAt': now,
            'version': _text(version),
            'verified': verified if isinstance(verified, bool) else None,
            'source': source,
            'runId': _text(run_id if run_id is not None else os.environ.get(RUN_ID_ENV), 128),
            'updatedAt': now,
            'note': NOTE,
        }
    return _update(net, change, path)


def record_erase(net, *, full, source=SOURCE_CLI, run_id=None, path=None):
    """Record an erase: ``full`` clears the image, a range marks it modified."""
    now = _now()

    def change(old):
        entry = dict(old) if isinstance(old, dict) else {'net': net}
        if full or entry.get('state') == STATE_ERASED:
            for key in _IMAGE_FIELDS:
                entry[key] = None
            entry['state'] = STATE_ERASED
        else:
            if entry.get('sha256') is None:
                # A range erase of a target we hold no image for: we know
                # only that something changed.
                for key in _IMAGE_FIELDS:
                    entry.setdefault(key, None)
            entry['state'] = STATE_MODIFIED
        entry.update({
            'net': net,
            'source': source,
            'runId': _text(run_id if run_id is not None else os.environ.get(RUN_ID_ENV), 128),
            'updatedAt': now,
            'note': NOTE,
        })
        return entry
    return _update(net, change, path)


def read(net=None, path=None):
    """Every entry (a dict keyed by net), or ``net``'s entry (or None)."""
    nets = _read_raw(path or store_path())
    if net is None:
        return nets
    return nets.get(net)


def snapshot(path=None):
    """Every entry as a list sorted by net, for a run record."""
    nets = _read_raw(path or store_path())
    return [nets[name] for name in sorted(nets) if isinstance(nets[name], dict)]
