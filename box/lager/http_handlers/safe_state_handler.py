# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Per-net safe state on :9000.

``PUT /nets/<name>/safe-state`` records what a net is put back to when a job
ends; ``POST /bench/safe`` puts every net that declares one into it now.
The restore itself lives in ``lager.safe_state``; the python-execution
service calls ``POST /bench/safe`` at the end of every ``lager python`` job,
because this process -- not that one -- is where the instrument sessions are
routed from.

Kept out of ``nets_handler`` so it can be registered, and fail to import, on
its own: ``/status`` advertises ``capabilities.benchSafeState`` only when these
routes are actually served.
"""

import logging
import threading

from flask import Flask, jsonify, request

from lager import safe_state
from lager.nets.net import Net

logger = logging.getLogger(__name__)

# One restore at a time. A `lager bench safe` that lands while a job-end
# restore is running waits for it instead of interleaving commands to the
# same instruments.
_restore_lock = threading.Lock()


def register_safe_state_routes(app: Flask) -> None:
    """Register the safe-state routes with the Flask app."""

    @app.route('/nets/<name>/safe-state', methods=['PUT'])
    def nets_set_safe_state(name):
        """Set or clear a saved net's safe state.

        Body: ``{"safe_state": "<value>" | null, "role": "<role>"?}``. Merges
        like ``/safety-limits``, so no other field on the record is disturbed.
        ``role`` narrows the change to the records of that role when one name
        is saved under several (a supply and a battery on one Keithley);
        without it, every record with the name is updated and each must accept
        the value. Validated against ``lager.safe_state.ALLOWED``.
        """
        payload = request.get_json(force=True, silent=True)
        if not isinstance(payload, dict) or 'safe_state' not in payload:
            return jsonify({'error': 'body must be {"safe_state": "<value>" | null}'}), 400
        role = payload.get('role')
        value = payload['safe_state']

        nets = [dict(n) for n in Net.get_local_nets()]
        matched = [n for n in nets if n.get('name') == name
                   and (role is None or n.get('role') == role)]
        if not matched:
            what = "no saved net named '%s'" % name
            if role is not None:
                what += " with role '%s'" % role
            return jsonify({'error': what}), 404

        normalized = None
        for record in matched:
            normalized, error = safe_state.validate(record.get('role'), value)
            if error:
                return jsonify({'error': "net '%s': %s" % (name, error)}), 400

        for record in matched:
            if normalized is None:
                record.pop('safe_state', None)
            else:
                record['safe_state'] = normalized
        Net.save_local_nets(nets)
        logger.info("safe state for net '%s' set to %s across %d record(s)",
                    name, normalized, len(matched))
        return jsonify({'ok': True, 'name': name, 'safe_state': normalized,
                        'records': len(matched)})

    @app.route('/bench/safe', methods=['GET'])
    def bench_safe_plan():
        """What ``POST /bench/safe`` would do, without doing it."""
        return jsonify({'nets': safe_state.plan(Net.get_local_nets())})

    @app.route('/bench/safe', methods=['POST'])
    def bench_safe_apply():
        """Put every net that declares a safe state into it now.

        Body (optional): ``{"reason": "cli" | "job-end" | "test-teardown",
        "job": "<id>", "nets": ["<name>", ...]}``. ``nets`` limits the restore
        to those nets (lager.testing restores the nets one test used); absent,
        every net that declares a safe state is restored.
        Always 200 with the report; ``ok`` says whether every net was
        restored. A failed net is a fact about the bench, not a bad request.
        """
        payload = request.get_json(force=True, silent=True)
        if not isinstance(payload, dict):
            payload = {}
        reason = str(payload.get('reason') or 'api')[:64]
        job = payload.get('job')
        job = str(job)[:64] if job else None
        nets = Net.get_local_nets()
        only = payload.get('nets')
        if isinstance(only, list):
            names = {n for n in only if isinstance(n, str)}
            nets = [n for n in nets if isinstance(n, dict) and n.get('name') in names]
        with _restore_lock:
            report = safe_state.apply(nets, reason=reason, job=job)
        return jsonify(report)
