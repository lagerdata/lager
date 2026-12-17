# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The bench policy, applied to nets a script drives in its own process.

Supplies, batteries, electronic loads and scopes reach their instrument
through ``hardware_service``'s ``/invoke``, a separate process that enforces
the policy for them. GPIO, DAC, UART, USB, I2C, SPI, the arm and a few others
are driven from inside the script's own process, where nothing outside the
script can stop it. For those, :func:`guard_net` wraps the object
``Net.get()`` returns, so a method that changes the bench is checked against
the policy first.

This tier is advisory. A script that imports a driver itself, or opens the
device node directly, is not checked here. It exists so that a script using
the lager API gets the same answer the CLI would, not to stop a script that
sets out to get around it.

With no policy set, or one in supervised mode, the net is returned unchanged:
the same object, the same type, at no cost.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .constants import NetType

# Roles driven in-process, and the policy action a non-read call performs on
# each. None means "derive it from the method name" (enable/disable/set).
_GUARDED_ROLES: Dict[Any, Optional[str]] = {
    NetType.GPIO: 'write',
    NetType.DAC: 'write',
    NetType.UART: 'send',
    NetType.SPI: 'write',
    NetType.I2C: 'write',
    NetType.Arm: 'move',
    NetType.Actuate: 'move',
    NetType.Usb: None,
    NetType.Router: None,
    NetType.Hsm: 'write',
    NetType.Solar: None,
}

# Method names that only read, on top of lager.safety.invoke_action's rules.
_EXTRA_READS = frozenset({
    'input', 'expect', 'readline', 'readlines', 'read_until', 'in_waiting',
    'lines', 'since', 'position', 'pubkey', 'objects', 'sign', 'blink',
    'transfer_read', 'level', 'value',
})


def _action_for(role: Any, method: str, args: tuple, kwargs: dict) -> Optional[str]:
    from .. import safety
    if method in _EXTRA_READS:
        return None
    if role == NetType.Usb:
        lowered = method.lower()
        if lowered in ('state', 'is_enabled', 'status'):
            return None
        if 'disable' in lowered or lowered == 'off':
            return 'disable'
        if lowered in ('enable', 'on'):
            return 'enable'
        return 'cycle'
    derived = safety.invoke_action(method, list(args), kwargs)
    if derived is None:
        return None
    fixed = _GUARDED_ROLES.get(role)
    if derived == 'disable' and role in (NetType.Arm, NetType.Actuate, NetType.Solar):
        return 'disable'
    return fixed or derived


class PolicyGuardedNet:
    """Delegates to a net, checking the bench policy before each change."""

    __slots__ = ('_lager_net', '_lager_name', '_lager_role')

    def __init__(self, net: Any, name: str, role: Any) -> None:
        object.__setattr__(self, '_lager_net', net)
        object.__setattr__(self, '_lager_name', name)
        object.__setattr__(self, '_lager_role', role)

    def __getattr__(self, attr: str) -> Any:
        target = getattr(self._lager_net, attr)
        if attr.startswith('_') or not callable(target):
            return target
        name, role = self._lager_name, self._lager_role

        def checked(*args: Any, **kwargs: Any) -> Any:
            action = _action_for(role, attr, args, kwargs)
            if action is not None:
                from .. import policy
                policy.check(name, action)
            return target(*args, **kwargs)

        checked.__name__ = attr
        checked.__doc__ = getattr(target, '__doc__', None)
        return checked

    def __setattr__(self, attr: str, value: Any) -> None:
        setattr(self._lager_net, attr, value)

    def __enter__(self) -> Any:
        entered = self._lager_net.__enter__()
        return self if entered is self._lager_net else entered

    def __exit__(self, *exc: Any) -> Any:
        return self._lager_net.__exit__(*exc)

    def __repr__(self) -> str:
        return repr(self._lager_net)

    def __dir__(self):
        return dir(self._lager_net)


def guard_net(name: str, net_type: Any, net: Any) -> Any:
    """``net``, wrapped when the bench policy is in force for its role."""
    if net is None or net_type not in _GUARDED_ROLES:
        return net
    from .. import policy
    effective = policy.load()
    if effective.state == policy.STATE_NONE:
        return net
    if effective.state != policy.STATE_INVALID and effective.mode == policy.SUPERVISED \
            and name not in effective.protected:
        return net
    return PolicyGuardedNet(net, name, net_type)
