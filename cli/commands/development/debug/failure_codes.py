# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Exit codes for a failed ``lager debug NET flash | erase | reset``.

Each failure gets the most specific documented code (``cli/exit_codes.py``),
so a script or an agent can tell from the exit status what to do next:

====  ==================  ===================================================
code  name                when
====  ==================  ===================================================
3     not_found           the debug net, or the probe it names, does not exist
4     unreachable         the box or its debug service did not answer
5     timeout             a request timed out; ``--wait-boot`` saw no match
6     locked              another operation on the box holds the probe
9     not_supported       the box is too old for the option given
12    bench_fault         the probe failed: missing, unusable, or its program
                          on the box died
1     failure             everything else, including a target that does not
                          answer, an image that did not program, and a failed
                          or (under ``--verify``) inconclusive read-back
====  ==================  ===================================================

"The probe cannot reach the target" is 1, not 12: an unpowered target looks
the same as one whose new firmware locked or reassigned the debug pins, and
an agent that caused the second must not be told the bench is broken. The
envelope's ``details.reason`` says ``target_not_responding``.

A newer box says why in its reply (``reason``, and ``fault`` for a bench
fault; see ``box/lager/debug/failure.py``). For an older box the
programmer's text is read the same way: the text lists here are kept in step
with that file, and test_debug_failure_codes pins the two together.
"""

from __future__ import annotations

import re

from ....exit_codes import (
    BENCH_FAULT,
    FAILURE,
    LOCKED,
    NOT_FOUND,
    NOT_SUPPORTED,
    TIMEOUT,
    UNREACHABLE,
)

TARGET_NOT_RESPONDING = 'target_not_responding'
PROGRAMMING_FAILED = 'programming_failed'
VERIFY_FAILED = 'verify_failed'
VERIFY_INCONCLUSIVE = 'verify_inconclusive'
PROBE_UNUSABLE = 'probe_unusable'
PROBE_ERROR = 'probe_error'
PROBE_BUSY = 'probe_busy'
BOOT_BANNER_NOT_SEEN = 'boot_banner_not_seen'

#: Reasons that mean the bench, not the firmware, failed.
BENCH_REASONS = frozenset({PROBE_UNUSABLE, PROBE_ERROR})

# Kept in step with `PROBE_UNUSABLE_TEXT` in box/lager/debug/failure.py.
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

# Kept in step with `TARGET_NOT_RESPONDING_TEXT` in box/lager/debug/failure.py.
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

_EXIT_FOR_REASON = {
    PROBE_UNUSABLE: BENCH_FAULT,
    PROBE_ERROR: BENCH_FAULT,
    PROBE_BUSY: LOCKED,
    BOOT_BANNER_NOT_SEEN: TIMEOUT,
}


def reason_from_text(text):
    """The reason a programmer's text shows, else None. Mirrors the box."""
    lowered = (text or '').lower()
    if any(sig in lowered for sig in PROBE_UNUSABLE_TEXT):
        return PROBE_UNUSABLE
    if any(sig in lowered for sig in TARGET_NOT_RESPONDING_TEXT):
        return TARGET_NOT_RESPONDING
    if _VERIFY_FAILED_RE.search(lowered):
        return VERIFY_FAILED
    if _PROGRAMMING_FAILED_RE.search(lowered):
        return PROGRAMMING_FAILED
    return None


def exit_for_reason(reason):
    return _EXIT_FOR_REASON.get(reason, FAILURE)


def from_reply(body, text=None):
    """``(exit_code, details)`` for a failed box reply body (a dict or None).

    A ``fault`` object with ``bench_fault`` true is exit 12, naming the
    probe's net; a ``reason`` the box gave wins over reading ``text``.
    """
    details = {}
    body = body if isinstance(body, dict) else {}
    fault = body.get('fault')
    reason = body.get('reason') if isinstance(body.get('reason'), str) else None
    if reason is None:
        reason = reason_from_text('\n'.join(
            str(part) for part in (body.get('error'), text) if part))
    if reason:
        details['reason'] = reason
    if isinstance(fault, dict) and fault.get('bench_fault') is True:
        for key in ('net', 'role', 'instrument', 'address'):
            if fault.get(key) is not None:
                details[key] = fault[key]
        details.setdefault('reason', PROBE_ERROR)
        return BENCH_FAULT, details
    return exit_for_reason(reason), details


def from_exception(exc, text=None):
    """``(exit_code, details)`` for an exception from a debug service call."""
    import requests

    if isinstance(exc, requests.exceptions.Timeout):
        return TIMEOUT, {'reason': 'request_timeout'}
    if isinstance(exc, requests.exceptions.ConnectionError):
        return UNREACHABLE, {'reason': 'debug_service_unreachable'}
    if isinstance(exc, requests.exceptions.HTTPError):
        response = getattr(exc, 'response', None)
        body = None
        status = None
        if response is not None:
            status = response.status_code
            try:
                body = response.json()
            except Exception:  # pylint: disable=broad-except
                body = None
        if status in (404, 405) and not (isinstance(body, dict) and body.get('reason')):
            if isinstance(body, dict) and str(body.get('error', '')).startswith('Unknown endpoint'):
                return NOT_SUPPORTED, {'reason': 'endpoint_missing'}
        if status == 503 and isinstance(body, dict) and (
                body.get('reason') == PROBE_BUSY or 'busy' in str(body.get('error', '')).lower()):
            return LOCKED, {'reason': PROBE_BUSY}
        return from_reply(body, text=text or str(exc))
    reason = reason_from_text('\n'.join(filter(None, (str(exc), text))))
    details = {'reason': reason} if reason else {}
    return exit_for_reason(reason), details


__all__ = [
    'BENCH_REASONS', 'BOOT_BANNER_NOT_SEEN', 'NOT_FOUND', 'PROBE_BUSY',
    'PROBE_ERROR', 'PROBE_UNUSABLE', 'PROGRAMMING_FAILED',
    'TARGET_NOT_RESPONDING', 'VERIFY_FAILED', 'VERIFY_INCONCLUSIVE',
    'exit_for_reason', 'from_exception', 'from_reply', 'reason_from_text',
]
