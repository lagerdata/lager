# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``/id``: read and write the bench and DUT UIDs of this Box's ID net.

A Box has at most one ID net (``lager id add`` refuses a second), so the
routes take no net name.

``GET /id`` answers ``{"net", "source", "bench", "dut"}``, with a UID null
when it is not set. ``PUT /id`` takes ``{"bench": uid|null, "dut":
uid|null}``; a key left out keeps its UID and null clears it. Writing needs
the bench policy's ``flash`` permission on the ID net, the permission a
firmware flash needs: rewriting a bench's identity is as consequential.

``"force": true`` overwrites a store holding something other than a valid
Lager ID.

Errors carry ``code``: ``no_id_net`` (404), ``several_id_nets`` (409),
``invalid`` (400), ``blank``/``corrupt``/``foreign`` (409, the store holds
no valid ID),
``unreadable`` (502) and ``unsupported`` (501).
"""
from __future__ import annotations

import logging

from flask import Flask, jsonify, request

from lager import policy
from lager.nets import id_net
from lager.nets.net import Net

from .policy_gate import refusal

logger = logging.getLogger(__name__)

_STATUS = {'invalid': 400, 'blank': 409, 'corrupt': 409, 'foreign': 409,
           'unreadable': 502, 'unsupported': 501}


def _error(code: str, message: str, status: int, **extra):
    return jsonify({'success': False, 'code': code, 'error': message, **extra}), status


def _the_id_net(nets):
    """``(record, None)`` or ``(None, error response)``."""
    found = id_net.id_records(nets)
    if not found:
        return None, _error('no_id_net', 'this Box has no ID net; add one with '
                            '`lager id add`', 404)
    if len(found) > 1:
        names = sorted(str(r.get('name')) for r in found)
        return None, _error('several_id_nets', 'this Box has %d ID nets (%s); '
                            'delete all but one' % (len(found), ', '.join(names)),
                            409, nets=names)
    return found[0], None


def _answer(record, uids):
    return jsonify({'success': True, 'net': record.get('name'),
                    'source': id_net.source_of(record),
                    'bench': uids['bench'], 'dut': uids['dut']})


def register_id_routes(app: Flask) -> None:
    """Register ``GET /id`` and ``PUT /id``."""

    @app.route('/id', methods=['GET'])
    def id_read():
        record, err = _the_id_net(Net.get_local_nets())
        if err is not None:
            return err
        try:
            return _answer(record, id_net.read(record))
        except id_net.IdError as exc:
            return _error(exc.code, exc.message, _STATUS.get(exc.code, 500),
                          net=record.get('name'), source=id_net.source_of(record))

    @app.route('/id', methods=['PUT'])
    def id_write():
        payload = request.get_json(force=True, silent=True)
        if not isinstance(payload, dict) or not ({'bench', 'dut'} & set(payload)):
            return _error('invalid', 'body must be {"bench": uid|null, "dut": uid|null}',
                          400)
        unknown = sorted(set(payload) - {'bench', 'dut', 'force'})
        if unknown:
            return _error('invalid', 'unknown key(s): %s' % ', '.join(unknown), 400)

        nets = [dict(n) for n in Net.get_local_nets()]
        record, err = _the_id_net(nets)
        if err is not None:
            return err
        refused = refusal(record.get('name'), 'flash')
        if refused is not None:
            return refused
        try:
            updated = id_net.write(record, bench=payload.get('bench', ...),
                                   dut=payload.get('dut', ...),
                                   force=payload.get('force') is True)
            uids = id_net.read(updated)
        except policy.PolicyDenied as refused:
            return jsonify({'success': False, **refused.as_dict()}), 403
        except id_net.IdError as exc:
            return _error(exc.code, exc.message, _STATUS.get(exc.code, 500),
                          net=record.get('name'), source=id_net.source_of(record))
        if updated is not record:
            nets = [updated if n is record else n for n in nets]
            Net.save_local_nets(nets)
        logger.info("ID net '%s' written: bench=%s dut=%s", record.get('name'),
                    uids['bench'], uids['dut'])
        return _answer(updated, uids)
