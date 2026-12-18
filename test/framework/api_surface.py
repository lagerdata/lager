# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Resolve a documented method on what ``Net.get`` really returns.

``Net.get(name, type=NetType.PowerSupply)`` returns a ``Net``. Its
``__getattr__`` goes to a per-instrument function mapper (``nets/mappers``),
and the mapper's ``__getattr__`` goes over RPC to the driver that
``hardware_service`` builds. So a name resolves, in order, on the ``Net``
class, the mapper class, then the driver class. Other net types return a
plain object, where a name resolves on its class.

These helpers follow that order without calling any ``__getattr__`` (which
answers any name), so a test can prove a listed method exists, and bind a
listed signature to the callable found. Shared by the API-reference oracle
(test/mcp/unit/test_api_reference_supply_battery.py) and the protocol
conformance test (test/unit/box/test_net_protocols.py).
"""

from __future__ import annotations

import inspect
from typing import Any, Iterable, Optional, Tuple


def import_dotted(dotted: str) -> Any:
    """The object at ``package.module.Name``."""
    mod_name, _, attr = dotted.rpartition(".")
    mod = __import__(mod_name, fromlist=[attr])
    return getattr(mod, attr)


def class_attr(cls: type, name: str) -> Any:
    """``name`` as defined on ``cls`` or a base, without ``__getattr__``."""
    for klass in cls.__mro__:
        if name in vars(klass):
            return vars(klass)[name]
    return None


def resolve(chain: Iterable[Tuple[str, Optional[type]]], name: str) -> Tuple[Optional[str], Any]:
    """``(where, attribute)`` for ``name`` on the first class in ``chain`` that has it."""
    for where, cls in chain:
        if cls is None:
            continue
        found = class_attr(cls, name)
        if found is not None:
            return where, found
    return None, None


def net_chain(net: Any, driver_cls: Optional[type] = None):
    """The resolution chain for an object ``Net.get`` returned."""
    chain = [("Net", type(net))]
    device = vars(net).get("device") if hasattr(net, "__dict__") else None
    if device is not None:
        chain.append(("mapper", type(device)))
    if driver_cls is not None:
        chain.append(("driver", driver_cls))
    return chain


def unwrap(func: Any) -> Any:
    """The plain function behind a staticmethod, classmethod or property getter."""
    if isinstance(func, (staticmethod, classmethod)):
        return func.__func__
    if isinstance(func, property):
        return func.fget
    return func


def bind_like(target: Any, reference: inspect.Signature) -> Optional[str]:
    """Why ``target`` cannot be called as ``reference`` says, or None if it can.

    Calls are tried twice: with every parameter ``reference`` lists, and with
    only its required ones. Positional-or-keyword parameters are passed by
    position, keyword-only ones by name. Both signatures include ``self``.
    """
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return None  # a builtin or C callable: nothing to check
    params = list(reference.parameters.values())[1:]  # drop self

    def call(required_only: bool):
        args: list = [None]
        kwargs: dict = {}
        for i, p in enumerate(params):
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                continue
            if required_only and p.default is not p.empty:
                continue
            if p.kind == p.KEYWORD_ONLY:
                kwargs[p.name] = i
            else:
                args.append(i)
        return args, kwargs

    for required_only in (False, True):
        args, kwargs = call(required_only)
        try:
            sig.bind(*args, **kwargs)
        except TypeError as exc:
            which = "required arguments" if required_only else "every argument"
            return f"cannot be called with {which} of {reference}: it is {sig} ({exc})"
    return None
