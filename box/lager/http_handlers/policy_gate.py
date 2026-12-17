# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The bench policy's gate for the :9000 command handlers.

Each handler that can change the bench calls :func:`refusal` with the net it
is about to touch and the action it is about to take, before it touches
anything. The handler runs in the box's HTTP service, not in the caller's
process, so a refusal here holds for every client: the CLI, the control
plane, MCP, and a script that calls the endpoint itself.

Instruments reached through ``hardware_service``'s ``/invoke`` are also gated
there. Gating them here as well means the caller gets the policy's own 403
body (and the CLI exit code 11) rather than a wrapped hardware error.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# Box-level operations that address no saved net. An envelope allows them by
# listing these names under `nets`, like a net: {"dfu": ["flash"]}.
RESERVED_DFU = 'dfu'
RESERVED_BLE = 'ble'
RESERVED_BLUFI = 'blufi'
RESERVED_POWER_UP = 'power-up'
RESERVED_NAMES = (RESERVED_DFU, RESERVED_BLE, RESERVED_BLUFI, RESERVED_POWER_UP)

# /net/command: the policy action for each (role, action) that changes the
# bench. An action of a listed role that is not named here falls back to
# lager.safety.invoke_action's read/actuate heuristic, which treats anything
# it does not recognise as an actuation.
NET_COMMAND_ACTIONS: Dict[str, Dict[str, Optional[str]]] = {
    'gpio': {
        'output': 'write', 'output_high': 'write', 'output_low': 'write',
        'input': None, 'wait_for_level': None,
    },
    'dac': {'set': 'write', 'read': None},
    'eload': {'enable': 'enable', 'disable': 'disable', 'range': 'set', 'von': 'set',
              'state': None},
    'solar': {'set': 'set', 'irradiance': 'set', 'resistance': 'set', 'stop': 'disable'},
    'spi': {'write': 'write', 'read_write': 'write', 'config': 'write', 'read': None},
    'i2c': {'write': 'write', 'config': 'write', 'read': None, 'scan': None},
    'arm': {
        'move': 'move', 'move_by': 'move', 'go_home': 'move', 'set_acceleration': 'move',
        'enable_motor': 'move', 'disable_motor': 'disable',
        'position': None, 'get_acceleration': None, 'read_and_save_position': None,
    },
    'router': {
        'access_list': None, 'dhcp_leases': None, 'interfaces': None, 'security_profiles': None,
        'system_info': None, 'wait_for_ready': None, 'wait_for_wireless_ready': None,
        'wireless_clients': None, 'wireless_interfaces': None, 'connect': None,
    },
    'mikrotik': {},  # Filled from 'router' below.
    'hsm': {
        'generate': 'write', 'delete': 'write',
        'info': None, 'objects': None, 'pubkey': None, 'sign': None, 'blink': None,
    },
}
NET_COMMAND_ACTIONS['mikrotik'] = NET_COMMAND_ACTIONS['router']

# The roles /net/command serves without a table above, all measurement-only.
_BUILT_IN_ROLES = frozenset(NET_COMMAND_ACTIONS) | frozenset({
    'adc', 'thermocouple', 'dmm', 'ble-sniffer', 'watt-meter', 'energy-analyzer',
    'scope', 'scope-channel', 'webcam', 'audio',
})


def _value_args(params: Any) -> list:
    if isinstance(params, dict) and params.get('value') is not None:
        return [params['value']]
    return []


def power_action(action: Optional[str], params: Any) -> Optional[str]:
    """The policy action for a /supply or /battery command, or None for a read.

    ``voltage`` with a value sets; without one it reads. ``state`` reads.
    """
    if not isinstance(action, str) or action in ('state', 'status'):
        return None
    from lager import safety
    return safety.invoke_action(action, _value_args(params), {})


def net_command_action(role: Optional[str], action: Optional[str], params: Any) -> Optional[str]:
    """The policy action for a /net/command request, or None for a read."""
    if not isinstance(action, str):
        return None
    table = NET_COMMAND_ACTIONS.get(role or '')
    if table is not None and action in table:
        return table[action]
    from lager import safety
    guessed = safety.invoke_action(action, _value_args(params), {})
    if role and role not in _BUILT_IN_ROLES:
        # A custom driver: the box cannot know what its actions do, so any
        # action that is not plainly a read needs `any` on the net.
        return 'any' if guessed is not None else None
    return guessed


def denial(net: Optional[str], action: Optional[str]) -> Optional[Dict[str, Any]]:
    """The policy's refusal body for ``action`` on ``net``, or None when allowed.

    For transports that do not answer with a Flask response (SocketIO).
    """
    if not action:
        return None
    from lager import policy, safety
    if not policy.role_is_gated(safety.role_for_policy(net)):
        return None
    try:
        policy.check(net or None, action)
    except policy.PolicyDenied as refused:
        return refused.as_dict()
    return None


def refusal(net: Optional[str], action: Optional[str]) -> Optional[Tuple[Any, int]]:
    """A ``(response, 403)`` when the policy refuses ``action`` on ``net``, else None."""
    body = denial(net, action)
    if body is None:
        return None
    from flask import jsonify
    return jsonify({'success': False, **body}), 403
