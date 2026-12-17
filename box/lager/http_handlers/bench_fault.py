# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The ``fault`` object a :9000 command handler puts on a hardware-error reply.

A 502 from ``/net/command``, ``/supply/command``, ``/battery/command`` or
``/usb/command`` carries::

    "fault": {"bench_fault": true, "net": "vbat", "role": "power-supply",
              "instrument": "Rigol_DP821", "address": "USB0::..."}

``bench_fault`` true means the instrument failed: it errored, it stopped
answering, or the service that drives it is down. The CLI then exits 12
(``bench_fault``) and names the instrument in its error envelope. False means
the 502 is not the bench's failure, for example a safety-limit refusal that
hardware_service returns as an error, and the CLI exits 1 as before.

A refusal by the net's safety limits also carries the refusal's ``reason``
(``safety_limit_exceeded``, for example) in the object. The CLI then exits 11
(``policy_denied``), the code for any refusal the bench made on purpose.

Only a box that sends this object gets exit 12. A 502 without one, from an
older box, keeps exit 1: its text alone cannot tell an instrument failure
from a safety refusal.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def fault_body(netname, role, bench_fault, reason=None):
    """The ``fault`` object for a failed command on ``netname``.

    ``reason`` is the refusal reason from :func:`refusal_reason`, if any.

    For a bench fault it names the net's instrument and address from the
    saved net, when the saved net has them. A lookup failure leaves them out:
    naming the instrument is a courtesy and must never cost the reply.
    """
    fault = {'bench_fault': bool(bench_fault), 'net': netname, 'role': role}
    if reason:
        fault['reason'] = reason
    if not bench_fault:
        return fault
    try:
        from lager.nets.device_identity import address_from_rec
        from lager.nets.net import Net
        for entry in Net.get_local_nets():
            if entry.get('name') != netname:
                continue
            if role is not None and entry.get('role') != role:
                continue
            if entry.get('instrument'):
                fault['instrument'] = entry.get('instrument')
            address = address_from_rec(entry)
            if address:
                fault['address'] = address
            break
    except Exception:  # pylint: disable=broad-except
        logger.debug('could not look up net %s for the fault reply', netname, exc_info=True)
    return fault


def is_bench_fault(exc):
    """Is ``exc`` an instrument failure? (False for a safety refusal.)"""
    try:
        return bool(getattr(exc, 'bench_fault', False))
    except Exception:  # pylint: disable=broad-except
        return False


#: Reasons a refusal by the net's safety limits carries (``lager.safety``).
_SAFETY_REASON_PREFIX = 'safety_'


def refusal_reason(exc):
    """The safety-limit refusal reason ``exc`` carries, or None.

    hardware_service answers a refusal with a ``reason`` such as
    ``safety_limit_exceeded``; the proxy raises it as a ``DeviceError``
    holding that reply.
    """
    try:
        payload = getattr(exc, 'payload', None)
        reason = payload.get('reason') if isinstance(payload, dict) else None
        if isinstance(reason, str) and reason.startswith(_SAFETY_REASON_PREFIX):
            return reason
    except Exception:  # pylint: disable=broad-except
        pass
    return None
