# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Per-net safety interlocks for instrument commands.

A bench can be driven by a script nobody read closely before it ran. A net
wired to a 3.7 V cell should not accept a 24 V setpoint because a loop index
leaked into a voltage argument, and a relay should not be cycled ten thousand
times because a retry had no backoff. This module enforces a ceiling that the
caller cannot raise.

Limits live on the saved-net record, so they describe the *net* -- the wire and
whatever is on the end of it -- rather than the instrument driving it. Swap the
supply and the ceiling follows the net. A net with no ``safety_limits`` key is
unrestricted, which keeps every existing bench working untouched.

Two tiers of enforcement, deliberately unequal:

* **Hard tier.** ``lager.hardware_service.invoke`` calls :func:`check` before
  dispatching any command to a driver. That service is a separate process, and
  for the nets it covers it is the only route to the instrument, so a test
  script cannot get around it.

* **Advisory tier.** The in-process dispatchers (``lager.power.*.dispatcher``)
  call the same :func:`check` before opening a VISA session directly. A script
  that imports a driver module itself, or shells out, defeats this tier. That
  is inherent to running inside the caller's own process -- it is a speed bump
  for honest mistakes, not a boundary. The guarantee rests on the hard tier.

``max_power`` is intentionally not supported. A single setter call establishes
one of voltage or current, never both, so a per-call power ceiling could not be
evaluated honestly. Declaring a limit that is silently ignored is worse than
declaring none.
"""
from __future__ import annotations

import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from lager.cache import get_nets_cache


class SafetyViolation(Exception):
    """A command was refused because it exceeded a configured net limit.

    Carries structured fields so callers can render a useful message without
    parsing prose.
    """

    def __init__(
        self,
        net_name: str,
        limit_kind: str,
        limit_value: float,
        requested: float,
        function_name: str,
    ) -> None:
        self.net_name = net_name
        self.limit_kind = limit_kind
        self.limit_value = limit_value
        self.requested = requested
        self.function_name = function_name
        super().__init__(
            f"Refused {function_name}({requested}) on net '{net_name}': "
            f"exceeds {limit_kind} of {limit_value} configured for this net."
        )

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body."""
        return {
            "error": str(self),
            "reason": "safety_limit_exceeded",
            "net": self.net_name,
            "function": self.function_name,
            "limit_kind": self.limit_kind,
            "limit": self.limit_value,
            "requested": self.requested,
        }


class ProtectionOffRefused(SafetyViolation):
    """Turning off a protection a net's ceiling depends on was refused.

    A subclass so that everything catching SafetyViolation refuses it the same
    way. There is no requested value to report, only the ceiling.
    """

    def __init__(
        self,
        net_name: str,
        limit_kind: str,
        limit_value: float,
        function_name: str,
    ) -> None:
        self.net_name = net_name
        self.limit_kind = limit_kind
        self.limit_value = limit_value
        self.requested = None
        self.function_name = function_name
        Exception.__init__(
            self,
            f"Refused {function_name} on net '{net_name}': this net has a "
            f"{limit_kind} of {limit_value}, and that protection must stay on.",
        )

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body."""
        return {
            "error": str(self),
            "reason": "safety_protection_off_refused",
            "net": self.net_name,
            "function": self.function_name,
            "limit_kind": self.limit_kind,
            "limit": self.limit_value,
        }


class RateLimitExceeded(Exception):
    """A guarded command was called too often on one net.

    Bounds a runaway loop. The window is per (net, function), so a test that
    legitimately sweeps voltage is not penalised by an unrelated relay cycling
    on another net.
    """

    def __init__(self, net_name: str, function_name: str, max_calls: int, window_s: float) -> None:
        self.net_name = net_name
        self.function_name = function_name
        self.max_calls = max_calls
        self.window_s = window_s
        super().__init__(
            f"Refused {function_name} on net '{net_name}': more than {max_calls} calls "
            f"in {window_s:g}s. Slow the loop, or raise LAGER_SAFETY_RATE_MAX."
        )

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body."""
        return {
            "error": str(self),
            "reason": "safety_rate_limit_exceeded",
            "net": self.net_name,
            "function": self.function_name,
            "max_calls": self.max_calls,
            "window_seconds": self.window_s,
        }


# Which limit key applies to which (role, driver method).
#
# Keyed on DRIVER method names -- what actually crosses the wire as the
# "function" field -- not on the dispatcher function that fronts them. The two
# diverge: the battery dispatcher's `set_ovp` calls `drv.ovp`, and the eload
# dispatcher's `set_constant_current` calls `drv.set_current`. Keying on the
# dispatcher names would guard nothing.
#
# A method absent from this table takes no value check: reads, state queries,
# and mode setters pass through untouched.
_VALUE_LIMITS: Dict[Tuple[str, str], str] = {
    # Programmable supplies: voltage()/current() set, ovp()/ocp() trip.
    ("power-supply", "voltage"): "max_voltage",
    ("power-supply", "ovp"): "max_voltage",
    ("power-supply", "current"): "max_current",
    ("power-supply", "ocp"): "max_current",
    ("power-supply-2q", "voltage"): "max_voltage",
    ("power-supply-2q", "ovp"): "max_voltage",
    ("power-supply-2q", "current"): "max_current",
    ("power-supply-2q", "ocp"): "max_current",
    # Channel setters (Rigol DP700/DP800, Siglent SPD1000). The DP800 mapper
    # calls these over /invoke with the channel as their second argument, so
    # a ceiling keyed only on voltage()/current() never saw a script's
    # setpoint on these supplies.
    ("power-supply", "set_channel_voltage"): "max_voltage",
    ("power-supply", "set_channel_current"): "max_current",
    ("power-supply", "set_channel_voltage_trigger"): "max_voltage",
    ("power-supply", "set_channel_current_trigger"): "max_current",
    ("power-supply", "set_overvoltage_protection_value"): "max_voltage",
    ("power-supply", "set_overcurrent_protection_value"): "max_current",
    # Keysight E36000 driver setters, callable directly over /invoke.
    ("power-supply", "set_voltage"): "max_voltage",
    ("power-supply", "set_current"): "max_current",
    # The trip setters POST /supply/command calls for its ovp and ocp actions
    # (the power-supply pair is listed with the channel setters above).
    ("power-supply-2q", "set_overvoltage_protection_value"): "max_voltage",
    ("power-supply-2q", "set_overcurrent_protection_value"): "max_current",
    # Battery simulators. There is no `voltage` setter -- the cell profile is
    # described by open-circuit and full/empty terminal voltages instead, and
    # every one of them can present a damaging potential to the DUT.
    ("battery", "voc"): "max_voltage",
    ("battery", "voltage_full"): "max_voltage",
    ("battery", "voltage_empty"): "max_voltage",
    ("battery", "ovp"): "max_voltage",
    ("battery", "current_limit"): "max_current",
    ("battery", "ocp"): "max_current",
    # Keithley driver setters, callable directly over /invoke. POST
    # /battery/command calls these, not the dispatcher's names above.
    ("battery", "set_ovp"): "max_voltage",
    ("battery", "set_ocp"): "max_current",
    ("battery", "set_voc"): "max_voltage",
    ("battery", "set_volt_full"): "max_voltage",
    ("battery", "set_volt_empty"): "max_voltage",
    ("battery", "set_current_limit"): "max_current",
    # Electronic loads take their setpoint positionally: set_current(2.0).
    ("eload", "set_current"): "max_current",
    ("eload", "set_voltage"): "max_voltage",
    # The driver's own setters, which set_current/set_voltage wrap.
    ("eload", "current"): "max_current",
    ("eload", "voltage"): "max_voltage",
}

# Setters whose setpoint parameter is named for the quantity rather than
# ``value``: set_current(current=9.0) must be read the same as set_current(9.0).
_SETPOINT_KWARGS: Dict[str, str] = {
    "set_current": "current",
    "set_voltage": "voltage",
}

# Setters that take a mode and its setpoint together, as (kind, value).
# POST /net/command programs an electronic load with apply_setpoint("cc", 2.0).
# Only the kinds named here have a ceiling. Resistance and power setpoints
# (cr, cp) take no value check and are not rate limited.
_KIND_SETPOINT_LIMITS: Dict[Tuple[str, str], Dict[str, str]] = {
    ("eload", "apply_setpoint"): {"cc": "max_current", "cv": "max_voltage"},
}

# Deliberately absent: the `solar` role. Its driver surface is irradiance,
# resistance, and MPP readbacks -- there is no voltage or current setpoint for
# a ceiling to apply to. Listing it would be decoration.

# Methods that count against the call-rate cap: everything with a value check,
# plus output enables and the protection-trip clears. Repeatedly clearing OVP
# is how a loop re-applies an overvoltage the instrument just refused.
_RATE_LIMITED_FUNCTIONS = frozenset(
    {function for _, function in _VALUE_LIMITS}
    | {"clear_ovp", "clear_ocp", "enable", "disable"}
)

_GUARDED_ROLES = frozenset({role for role, _ in _VALUE_LIMITS})

# Driver methods that turn off the instrument's own trip, and the ceiling each
# one would leave with nothing behind it. A net with that ceiling refuses them:
# the ceiling only stops a setpoint, and the trip is what stops the DUT drawing
# or seeing too much once the output is on. Any role, because the question is
# what the net declares, not which instrument is driving it.
_PROTECTION_OFF: Dict[str, str] = {
    "disable_ocp": "max_current",
    "disable_overcurrent_protection": "max_current",
    "disable_ovp": "max_voltage",
    "disable_overvoltage_protection": "max_voltage",
}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _rate_window_seconds() -> float:
    return _env_float("LAGER_SAFETY_RATE_WINDOW", 10.0)


def _rate_max_calls() -> int:
    return _env_int("LAGER_SAFETY_RATE_MAX", 60)


# Fixed-window counter, keyed by (net, function): (window_start, count).
# Fixed rather than sliding on purpose -- a runaway loop trips it in the first
# window either way, and the state stays O(1) per key with no timestamp list.
_rate_state: Dict[Tuple[str, str], Tuple[float, int]] = {}
_rate_lock = threading.Lock()


def reset_rate_state() -> None:
    """Clear all rate-limit counters. For tests."""
    with _rate_lock:
        _rate_state.clear()


def limits_for_net(net_name: str) -> Optional[Dict[str, Any]]:
    """Return the ``safety_limits`` dict for a net, or None if unrestricted.

    Always read through :class:`lager.cache.NetsCache`, never from a
    caller-supplied payload -- see :func:`check`. While a bench policy is in
    force, the limits it signed are merged in and the stricter value of each
    wins (:func:`lager.policy.effective_limits`), so editing the saved-nets
    file cannot raise a ceiling.
    """
    if not net_name:
        return None
    record = get_nets_cache().find_by_name(net_name)
    saved = record.get("safety_limits") if record else None
    if not isinstance(saved, dict) or not saved:
        saved = None
    limits = _policy().effective_limits(net_name, saved)
    if not isinstance(limits, dict) or not limits:
        return None
    return limits


def _policy():
    """``lager.policy``, imported late: it is optional for this module's tests."""
    from lager import policy
    return policy


def role_for_net(net_name: str) -> Optional[str]:
    """Return the configured role for a net, or None if it is not saved."""
    if not net_name:
        return None
    record = get_nets_cache().find_by_name(net_name)
    if not record:
        return None
    role = record.get("role")
    return role if isinstance(role, str) else None


def is_guarded(role: Optional[str], function_name: str) -> bool:
    """True when this (role, function) is subject to any interlock."""
    if not role:
        return False
    if ((role, function_name) in _VALUE_LIMITS or (role, function_name) in _KIND_SETPOINT_LIMITS
            or function_name in _PROTECTION_OFF):
        return True
    return role in _GUARDED_ROLES and function_name in _RATE_LIMITED_FUNCTIONS


def _coerce_float(candidate: Any) -> Optional[float]:
    """Best-effort numeric coercion. None when the value is not a number."""
    if candidate is None or isinstance(candidate, bool):
        return None
    try:
        return float(candidate)
    except (TypeError, ValueError):
        return None


def _enforce(
    net_name: str,
    function_name: str,
    limits: Dict[str, Any],
    limit_key: str,
    requested: Optional[float],
) -> None:
    """Raise if a requested value exceeds the configured ceiling for ``limit_key``."""
    if requested is None:
        return
    configured = limits.get(limit_key)
    if not isinstance(configured, (int, float)) or isinstance(configured, bool):
        return
    # abs(): a two-quadrant supply legitimately sources negative voltage, and a
    # -24 V setpoint is exactly as damaging as +24 V. NaN compares false
    # against any ceiling, so it is refused explicitly rather than let through.
    if math.isnan(requested) or abs(requested) > float(configured):
        raise SafetyViolation(
            net_name=net_name,
            limit_kind=limit_key,
            limit_value=float(configured),
            requested=requested,
            function_name=function_name,
        )


def extract_value(args: Any, kwargs: Any) -> Optional[float]:
    """Pull the setpoint out of a call, positional or keyword.

    The power setters are all ``f(value=None, ...)``, and callers use both
    forms. Returns None when no numeric setpoint is present, which is the
    read case (``voltage()`` with no argument queries rather than sets).
    """
    candidate: Any = None
    if isinstance(kwargs, dict) and kwargs.get("value") is not None:
        candidate = kwargs["value"]
    elif isinstance(args, (list, tuple)) and args and args[0] is not None:
        candidate = args[0]

    if candidate is None or isinstance(candidate, bool):
        return None
    try:
        return float(candidate)
    except (TypeError, ValueError):
        return None


def _kind_and_value(args: Any, kwargs: Any) -> Tuple[Optional[str], Optional[float]]:
    """Pull ``(kind, value)`` out of a call such as ``apply_setpoint("cc", 2.0)``.

    The kind is lowercased, as the driver reads it. Either part may be passed
    by keyword. The value is None when it is not a number.
    """
    positional = list(args) if isinstance(args, (list, tuple)) else []
    named = kwargs if isinstance(kwargs, dict) else {}
    kind = named.get("kind", positional[0] if positional else None)
    value = named.get("value", positional[1] if len(positional) > 1 else None)
    kind = kind.lower() if isinstance(kind, str) else None
    return kind, _coerce_float(value)


def check(
    net_name: Optional[str],
    function_name: str,
    args: Any = None,
    kwargs: Any = None,
    role: Optional[str] = None,
) -> None:
    """Enforce the configured limits for one command. Raises on violation.

    Args:
        net_name: The saved-net name. Required for any guarded call.
        function_name: The driver method about to run.
        args: Positional arguments for that method.
        kwargs: Keyword arguments for that method.
        role: The net's role, if the caller already resolved it. Looked up
            when omitted.

    Raises:
        SafetyViolation: The requested setpoint exceeds a configured ceiling,
            or the command would turn off a protection that ceiling relies on.
        RateLimitExceeded: Too many guarded calls on this net in the window.

    Note the ordering: the value check runs before the rate check, so a
    genuinely unsafe setpoint is reported as unsafe rather than as "too fast"
    when both would trip.
    """
    resolved_role = role if role is not None else role_for_net(net_name or "")
    if not is_guarded(resolved_role, function_name):
        return

    limits = limits_for_net(net_name or "")
    if not limits:
        # No ceiling configured for this net. Unrestricted by design: benches
        # that predate limits keep working, and the rate cap is a property of
        # having limits at all, not a global throttle.
        return

    ceiling_key = _PROTECTION_OFF.get(function_name)
    if ceiling_key is not None:
        ceiling = limits.get(ceiling_key)
        if isinstance(ceiling, (int, float)) and not isinstance(ceiling, bool):
            raise ProtectionOffRefused(
                net_name or "", ceiling_key, float(ceiling), function_name)

    kind_limits = _KIND_SETPOINT_LIMITS.get((resolved_role or "", function_name))
    if kind_limits is not None:
        kind, requested = _kind_and_value(args, kwargs)
        kind_limit_key = kind_limits.get(kind)
        if kind_limit_key is None:
            return
        _enforce(net_name or "", function_name, limits, kind_limit_key, requested)
        _check_rate(net_name or "", function_name)
        return

    limit_key = _VALUE_LIMITS.get((resolved_role or "", function_name))
    if limit_key is not None:
        requested = extract_value(args, kwargs)
        setpoint_kwarg = _SETPOINT_KWARGS.get(function_name)
        if requested is None and setpoint_kwarg and isinstance(kwargs, dict):
            requested = _coerce_float(kwargs.get(setpoint_kwarg))
        _enforce(net_name or "", function_name, limits, limit_key, requested)

    # The power setters take the protection trips inline -- voltage(value=3.7,
    # ovp=30.0) sets a 30 V trip while the setpoint itself looks harmless.
    # Checking only the primary value would leave the instrument's own guard
    # raised above the net's ceiling, which is most of the protection gone.
    if isinstance(kwargs, dict):
        for trip_kwarg, trip_limit_key in (("ovp", "max_voltage"), ("ocp", "max_current")):
            if kwargs.get(trip_kwarg) is not None:
                _enforce(
                    net_name or "",
                    f"{function_name}({trip_kwarg}=)",
                    limits,
                    trip_limit_key,
                    _coerce_float(kwargs[trip_kwarg]),
                )

    if function_name in _RATE_LIMITED_FUNCTIONS:
        _check_rate(net_name or "", function_name)


class DestructiveOperationRefused(Exception):
    """A destructive debug operation was refused for this net.

    Erase and flash are the normal business of a hardware test, so they are
    permitted unless a net explicitly opts out. A net carrying a golden sample,
    a provisioned production unit, or a part whose bootloader cannot be
    recovered sets ``allow_destructive: false`` and stops being writable.
    """

    def __init__(self, net_name: str, operation: str) -> None:
        self.net_name = net_name
        self.operation = operation
        super().__init__(
            f"Refused {operation} on net '{net_name}': this net is configured "
            f"with allow_destructive: false."
        )

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body."""
        return {
            "error": str(self),
            "reason": "safety_destructive_refused",
            "net": self.net_name,
            "operation": self.operation,
        }


def check_destructive(net: Any, operation: str) -> None:
    """Gate an irreversible debug operation (erase, flash) on a net's policy.

    Deliberately NOT an env flag defaulting to off. Flashing is what a hardware
    test does -- gating it globally would break every existing bench and the
    automated review path on upgrade, which is a real cost paid for no gain on
    the benches nobody was worried about. Opting a specific net out is the
    proportionate control, and it stays dormant until someone uses it.

    Args:
        net: The net record or payload identifying the target.
        operation: Human-readable operation name, used in the refusal.

    Raises:
        DestructiveOperationRefused: The net forbids destructive operations.
    """
    net_name = resolve_net_name(net)
    if not net_name:
        return
    limits = limits_for_net(net_name)
    if not limits:
        return
    if limits.get("allow_destructive") is False:
        raise DestructiveOperationRefused(net_name, operation)


class UnidentifiedNet(Exception):
    """A guarded command arrived without enough information to identify its net.

    Only raised on a box that has at least one net with limits configured. On a
    bench with no limits anywhere the interlock is dormant and this never fires,
    so adding limits is what turns enforcement on -- there is no flag day.
    """

    def __init__(self, function_name: str) -> None:
        self.function_name = function_name
        super().__init__(
            f"Refused {function_name}: the target net could not be identified, and this box "
            f"has safety limits configured. Include the net name in the request."
        )

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body."""
        return {
            "error": str(self),
            "reason": "safety_net_unidentified",
            "function": self.function_name,
        }


_POSSIBLY_GUARDED_FUNCTIONS = frozenset(
    set(_RATE_LIMITED_FUNCTIONS)
    | {function for _, function in _VALUE_LIMITS}
    | {function for _, function in _KIND_SETPOINT_LIMITS}
    | set(_PROTECTION_OFF)
)


def any_limits_configured() -> bool:
    """True when at least one saved net on this box declares safety limits,
    or the bench policy signed limits for one."""
    for record in get_nets_cache().get_nets():
        limits = record.get("safety_limits")
        if isinstance(limits, dict) and limits:
            return True
    effective = _policy().load()
    for binding in (effective.bindings or {}).values():
        limits = binding.get("safety_limits") if isinstance(binding, dict) else None
        if isinstance(limits, dict) and limits:
            return True
    return False


class NetBindingMismatch(UnidentifiedNet):
    """A request named one saved net but addressed another net's instrument.

    The hard tier keys its limits, and the bench policy its decisions, on the
    net's name. A caller who could pair a lenient net's name with a strict
    net's address or channel would get the lenient net's treatment for the
    strict net's wire, so a request whose name and endpoint disagree is
    refused outright.
    """

    def __init__(self, net_name: str, function_name: str = "") -> None:
        self.net_name = net_name
        self.function_name = function_name
        Exception.__init__(
            self,
            f"Refused {function_name or 'the command'}: the request names net '{net_name}' "
            f"but addresses a different instrument or channel than that net is saved with.",
        )

    def as_dict(self) -> Dict[str, Any]:
        """Serialize for an HTTP error body."""
        return {
            "error": str(self),
            "reason": "safety_net_binding_mismatch",
            "net": self.net_name,
            "function": self.function_name,
        }


def _channel_of(info: Dict[str, Any]) -> Any:
    channel = info.get("channel")
    return info.get("pin") if channel is None else channel


def _same_value(a: Any, b: Any) -> bool:
    """Equal, tolerating ``1`` vs ``"1"`` (records and payloads differ)."""
    return a == b or str(a).strip().lower() == str(b).strip().lower()


def _reference_for(name: str) -> Optional[Dict[str, Any]]:
    """What ``name`` is bound to: the signed policy binding, else the saved net.

    The signed binding wins because the saved-nets file is writable from
    inside the container and the policy is not.
    """
    binding = _policy().binding_for(name)
    if binding and binding.get("address"):
        return binding
    return get_nets_cache().find_by_name(name)


def _signed_owners(address: Any, channel: Any) -> List[str]:
    """Names the bench policy signed for this address (and channel)."""
    effective = _policy().load()
    if effective.state not in ("active", "expired"):
        return []
    owners = []
    for net_name, binding in (effective.bindings or {}).items():
        if not isinstance(binding, dict) or not binding.get("address"):
            continue
        if not _same_value(binding["address"], address):
            continue
        bound_channel = _channel_of(binding)
        if channel is not None and bound_channel is not None and not _same_value(bound_channel, channel):
            continue
        owners.append(net_name)
    return owners


def _match_endpoint(address: Any, channel: Any) -> Optional[str]:
    """The saved net that owns this address (and channel, when given)."""
    for record in get_nets_cache().get_nets():
        if record.get("address") != address:
            continue
        record_channel = _channel_of(record)
        if channel is not None and record_channel is not None and not _same_value(record_channel, channel):
            continue
        candidate = record.get("name")
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def resolve_net_name(net_info: Any, function_name: str = "") -> Optional[str]:
    """Identify which saved net a request refers to.

    A request may carry the net's ``name``, its ``address`` and ``channel``,
    or both. When both are present they must agree with what that net is
    saved (or, under a bench policy, signed) with, or
    :class:`NetBindingMismatch` is raised. A name that matches no saved net
    falls back to the address, so a made-up name cannot shed the limits of
    the instrument it actually addresses.

    The returned name is only ever used as a *lookup key* into the saved-net
    records. Limits themselves are never read from ``net_info`` -- that payload
    is attacker-controlled on a shared box, and trusting a limit from it would
    let a caller raise its own ceiling by asking nicely.
    """
    if not isinstance(net_info, dict):
        return None

    name = net_info.get("name")
    address = net_info.get("address")
    channel = _channel_of(net_info)

    if address:
        owners = _signed_owners(address, channel)
        if owners and name not in owners:
            # Under a policy the signed bindings decide who owns an endpoint.
            # A name the policy did not sign for it -- a renamed or newly
            # added saved net -- is refused rather than trusted.
            raise NetBindingMismatch(name if isinstance(name, str) and name else "?",
                                     function_name)
        if owners and not name:
            return owners[0] if len(owners) == 1 else _match_endpoint(address, channel) or owners[0]

    if isinstance(name, str) and name:
        reference = _reference_for(name)
        if reference is None:
            # Not a saved net. If the endpoint belongs to one, that is the net.
            if address:
                return _match_endpoint(address, channel) or name
            return name
        ref_address = reference.get("address")
        if address and ref_address and not _same_value(ref_address, address):
            raise NetBindingMismatch(name, function_name)
        ref_channel = _channel_of(reference)
        if (address and channel is not None and ref_channel is not None
                and not _same_value(ref_channel, channel)):
            raise NetBindingMismatch(name, function_name)
        return name

    if not address:
        return None
    return _match_endpoint(address, channel)


# Driver parameters that pick an output on a multi-channel instrument. A
# call that passes one picks the output explicitly, overriding the channel
# the net was saved with.
_CHANNEL_PARAMETERS = ("channel", "source", "chan")


def check_channel_args(func: Any, args: Any, kwargs: Any, net_info: Any,
                       net_name: Optional[str], function_name: str) -> None:
    """Refuse a driver call whose explicit channel argument is not the net's.

    The DP800 mapper passes the channel as an argument
    (``set_channel_voltage(3.3, 1)``), so a request for net A's channel 2
    could otherwise write channel 1 under A's limits. Binds the call to the
    driver method's signature to find the argument, whatever its position.
    """
    if not net_name or not isinstance(net_info, dict):
        return
    import inspect
    try:
        bound = inspect.signature(func).bind_partial(*(args or ()), **(kwargs or {}))
    except (TypeError, ValueError):
        return  # Not introspectable, or the call is malformed; the driver says so.
    reference = _reference_for(net_name) or net_info
    expected = _channel_of(reference)
    if expected is None:
        return
    for parameter in _CHANNEL_PARAMETERS:
        value = bound.arguments.get(parameter)
        if value is not None and not _same_value(value, expected):
            raise NetBindingMismatch(net_name, function_name)


def check_invocation(
    net_info: Any,
    function_name: str,
    args: Any = None,
    kwargs: Any = None,
) -> Optional[str]:
    """Hard-tier entry point, called by ``lager.hardware_service.invoke``.

    Returns the resolved net name (None when unidentified).

    Raises:
        SafetyViolation: The setpoint exceeds a configured ceiling.
        RateLimitExceeded: Too many guarded calls on this net.
        UnidentifiedNet: A guarded call whose net could not be identified on a
            box that has limits configured, or whose name and endpoint disagree.
        lager.policy.PolicyDenied: The bench policy does not allow this action.
    """
    net_name = resolve_net_name(net_info, function_name)
    action = invoke_action(function_name, args, kwargs)
    if action is not None:
        policy = _policy()
        role = role_for_policy(net_name, net_info)
        if policy.role_is_gated(role):
            policy.check(net_name, action)
    if not net_name:
        if function_name in _POSSIBLY_GUARDED_FUNCTIONS and any_limits_configured():
            raise UnidentifiedNet(function_name)
        return None
    check(net_name, function_name, args, kwargs)
    return net_name


def role_for_policy(net_name: Optional[str], net_info: Any = None) -> Optional[str]:
    """The role the policy judges a call by: the signed binding, else the saved net.

    Never the payload's own ``role``: a caller could claim a measurement role
    to skip the gate. An unidentified net therefore has no role and is gated.
    """
    del net_info  # Deliberately unused; see above.
    binding = _policy().binding_for(net_name) if net_name else None
    if binding and isinstance(binding.get("role"), str):
        return binding["role"]
    return role_for_net(net_name or "")


# Driver method names that only read. Matched by prefix or suffix: drivers are
# many and inconsistent, and anything not recognised here is treated as an
# actuation, which is the safe way to be wrong.
_READ_PREFIXES = (
    "get", "read", "measure", "query", "is_", "has_", "list", "identify", "idn",
    "fetch", "check", "wait_for", "status", "describe", "info", "health", "ping",
    "capture", "acquire", "stream", "snapshot", "scan", "find", "count", "sample",
)
_READ_SUFFIXES = ("_is_tripped", "_is_enabled", "_status", "_state", "_info")
_READ_NAMES = frozenset({
    "close", "open", "connect", "disconnect", "reconnect", "release", "__repr__",
    "errors", "error", "mode", "channels", "range", "state", "position",
})
# Value-style getters/setters: a read with no argument, a set with one.
_VALUE_STYLE = frozenset({
    "voltage", "current", "power", "resistance", "ovp", "ocp", "voc", "esr",
    "voltage_full", "voltage_empty", "current_limit", "capacity", "soc",
    "irradiance", "temperature", "frequency",
})


# Driver calls that need the policy's ``flash`` action rather than ``set``:
# rewriting an ID net's UIDs is as consequential as flashing firmware.
_FLASH_FUNCTIONS = frozenset({"write_id_record", "write_id_file"})


def invoke_action(function_name: str, args: Any = None, kwargs: Any = None) -> Optional[str]:
    """The bench-policy action a driver call performs, or None for a read."""
    name = (function_name or "").lower()
    if not name or name.startswith("_"):
        return None
    if name in _FLASH_FUNCTIONS:
        return "flash"
    if name in _PROTECTION_OFF:
        return "set"
    if name in _VALUE_STYLE:
        has_value = extract_value(args, kwargs) is not None or bool(
            isinstance(kwargs, dict) and any(v is not None for v in kwargs.values()))
        return "set" if has_value else None
    if name in _READ_NAMES or name.startswith(_READ_PREFIXES) or name.endswith(_READ_SUFFIXES):
        return None
    if "disable" in name or name.endswith("_off") or name in ("off", "output_off", "stop"):
        return "disable"
    if "enable" in name or name.endswith("_on") or name in ("on", "output_on", "start"):
        return "enable"
    return "set"


def _check_rate(net_name: str, function_name: str) -> None:
    """Fixed-window call cap for one (net, function)."""
    window = _rate_window_seconds()
    max_calls = _rate_max_calls()
    key = (net_name, function_name)
    now = time.monotonic()

    with _rate_lock:
        window_start, count = _rate_state.get(key, (now, 0))
        if now - window_start >= window:
            window_start, count = now, 0
        count += 1
        _rate_state[key] = (window_start, count)
        exceeded = count > max_calls

    if exceeded:
        raise RateLimitExceeded(net_name, function_name, max_calls, window)
