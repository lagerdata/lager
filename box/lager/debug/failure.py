# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Why a debug operation (flash, erase, reset, connect) failed.

The debug service adds two keys to a failed reply so the CLI can choose an
exit code without reading the programmer's log:

* ``reason`` -- a short stable word: ``target_not_responding``,
  ``programming_failed``, ``verify_failed``, ``verify_inconclusive``,
  ``probe_unusable``, ``probe_error`` or ``probe_busy``. Absent when nothing
  more specific than the message is known.
* ``fault`` -- present when the bench failed rather than the firmware: the
  probe is missing, unusable, or its software on the box died. It has the
  shape of the instrument replies' ``fault`` object
  (``lager.http_handlers.bench_fault.fault_body``), so the CLI handles both
  the same way and exits 12 (``bench_fault``).

"The probe cannot reach the target" is deliberately NOT a bench fault. A
target that is unpowered looks the same as one whose new firmware locked
or reassigned the debug pins, and the second is the agent's own doing: it
must not be told the bench is broken. It is ``target_not_responding``, and
the CLI exits 1.

The text patterns are kept in step with ``failure_codes.py`` in
``cli/commands/development/debug/``, which reads an older box's text the
same way. test_debug_failure_reason pins the two together.
"""

from __future__ import annotations

import re

TARGET_NOT_RESPONDING = 'target_not_responding'
PROGRAMMING_FAILED = 'programming_failed'
VERIFY_FAILED = 'verify_failed'
VERIFY_INCONCLUSIVE = 'verify_inconclusive'
PROBE_UNUSABLE = 'probe_unusable'
PROBE_ERROR = 'probe_error'
PROBE_BUSY = 'probe_busy'

#: Reasons that mean the bench, not the firmware, failed.
BENCH_REASONS = frozenset({PROBE_UNUSABLE, PROBE_ERROR})

# The probe itself could not be used: not on USB, claimed by another client,
# the wrong kind for the selected interface, or its program on the box died.
# Kept in step with `PROBE_UNUSABLE_TEXT` in the CLI's failure_codes.py.
PROBE_UNUSABLE_TEXT = (
    'connecting to j-link via usb...failed',
    'j-link connection not established yet but required for command',
    'cannot connect to the probe/programmer',
    'is not supported by the connected probe',
    'no j-link found',
    'cannot connect to j-link',
    'jlinkexe exited',
    'libusb_open() failed',
    'libusb_error',
    'error: open failed',
    'unable to find a matching cmsis-dap device',
    'no device found',
    'unable to open ftdi device',
)

# The probe works but the target does not answer it.
# Kept in step with `TARGET_NOT_RESPONDING_TEXT` in failure_codes.py.
TARGET_NOT_RESPONDING_TEXT = (
    'could not connect to target',
    'could not connect to the target',
    'cannot connect to target',
    'failed to power up dap',
    'target connection not established yet but required for command',
    'error connecting dp',
    'target not examined yet',
)

_VERIFY_FAILED_RE = re.compile(
    r'(?:verification failed\b|verify failed\b|uncached qspi read-back mismatch'
    r'|checksum mismatch)',
    re.IGNORECASE,
)

_PROGRAMMING_FAILED_RE = re.compile(
    r'(?:failed to download ramcode|failed to prepare for programming'
    r'|programming failed|verification of ramcode failed'
    r'|error while determining flash info|printed no `downloading file`'
    r'|but no `flash download`|printed no `erasing done'
    r'|does not read back as 0xff|nothing was programmed|nothing was erased'
    r'|flash write failed|failed erasing)',
    re.IGNORECASE,
)

# Lines that say the programmer's own read-back compare was skipped or could
# not finish (jlink._verify_bin_uncached). The flash itself went through.
_VERIFY_INCONCLUSIVE_RE = re.compile(
    r'^\s*WARNING: uncached verify (?:skipped|could not complete)\b.*$',
    re.IGNORECASE | re.MULTILINE,
)


def classify(text, exc=None):
    """``(reason, bench_fault)`` for a failure described by ``text`` / ``exc``.

    ``reason`` is None when nothing better than the message is known.
    """
    if exc is not None and _exc_is_bench_fault(exc):
        reason = _classify_text(str(exc) + '\n' + (text or ''))
        if reason in (None, PROGRAMMING_FAILED):
            reason = PROBE_ERROR
        return reason, reason in BENCH_REASONS
    reason = _classify_text('\n'.join(filter(None, (text, str(exc) if exc else None))))
    return reason, reason in BENCH_REASONS


def _classify_text(text):
    lowered = (text or '').lower()
    # Probe trouble first: a probe that dropped off USB also leaves
    # "could not connect to target" behind it.
    if any(sig in lowered for sig in PROBE_UNUSABLE_TEXT):
        return PROBE_UNUSABLE
    if any(sig in lowered for sig in TARGET_NOT_RESPONDING_TEXT):
        return TARGET_NOT_RESPONDING
    if _VERIFY_FAILED_RE.search(lowered):
        return VERIFY_FAILED
    if _PROGRAMMING_FAILED_RE.search(lowered):
        return PROGRAMMING_FAILED
    return None


def _exc_is_bench_fault(exc):
    try:
        from lager.exceptions import LagerBackendError
    except Exception:  # pylint: disable=broad-except
        return False
    if not isinstance(exc, LagerBackendError):
        return False
    try:
        return bool(getattr(exc, 'bench_fault', False))
    except Exception:  # pylint: disable=broad-except
        return False


def verify_outcome(output_lines):
    """``(verified, note)`` for a flash that the programmer reported done.

    ``verified`` is True when the programmer's read-back compare ran and
    passed (both backends compare by default), and None with ``note`` naming
    the line when the compare was skipped or could not finish. A failed
    compare is never "done", so False does not arise here.
    """
    joined = '\n'.join(str(line) for line in (output_lines or []))
    match = _VERIFY_INCONCLUSIVE_RE.search(joined)
    if match:
        return None, match.group(0).strip()
    return True, None


def failure_body(message, *, net_name=None, text=None, exc=None, reason=None):
    """The JSON body of a failed debug reply: ``error``, ``status``, and
    ``reason`` / ``fault`` when they are known."""
    body = {'error': message, 'status': 'error'}
    if reason is None:
        reason, bench = classify(text if text is not None else message, exc)
    else:
        bench = reason in BENCH_REASONS
    if reason:
        body['reason'] = reason
    if bench:
        body['fault'] = _fault(net_name)
    return body


def _fault(net_name):
    try:
        from lager.http_handlers.bench_fault import fault_body
        fault = fault_body(net_name, 'debug', True)
    except Exception:  # pylint: disable=broad-except
        fault = {'bench_fault': True, 'net': net_name, 'role': 'debug'}
    return fault
