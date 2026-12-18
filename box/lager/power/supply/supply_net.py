# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import abc

from lager.util.reading import reading
# Import unified exceptions from centralized module
from lager.exceptions import (
    SupplyBackendError,
    LibraryMissingError,
    DeviceNotFoundError,
)

# Re-export for backward compatibility
__all__ = ['SupplyBackendError', 'LibraryMissingError', 'DeviceNotFoundError', 'SupplyNet', 'reading']


def _safe(fn, default=None):
    """Run a single monitor-field read, degrading to `default` on any error.

    One flaky field (e.g. :OUTP:MODE? unsupported by a DP711 firmware, a
    measure_power overflow, a transient bus error) must cost only that field,
    not the whole get_monitor_state() gather — the WebSocket monitor and the
    HTTP 'state' action both drop the entire structured state if this raises.
    """
    try:
        return fn()
    except Exception:
        return default


class SupplyNet(abc.ABC):
    """Abstract base class defining the interface for a power supply backend."""

    @abc.abstractmethod
    def voltage(self, value: float | None = None,
                ocp: float | None = None,
                ovp: float | None = None) -> float | None:
        """Set or read the net's voltage. If `value` is provided, set the output voltage and return None; otherwise print the present voltage and return it."""
        raise NotImplementedError

    @abc.abstractmethod
    def current(self, value: float | None = None,
                ocp: float | None = None,
                ovp: float | None = None) -> float | None:
        """Set or read the net's current. If `value` is provided, set the output current and return None; otherwise print the present current and return it."""
        raise NotImplementedError

    @abc.abstractmethod
    def enable(self) -> None:
        """Enable (turn on) the supply output for this net."""
        raise NotImplementedError

    @abc.abstractmethod
    def disable(self) -> None:
        """Disable (turn off) the supply output for this net."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_mode(self) -> None:
        """Set the instrument mode to DC power supply (if applicable)."""
        raise NotImplementedError

    @abc.abstractmethod
    def state(self) -> dict:
        """Print a comprehensive power state for this net and return it.

        Drivers print the human-readable report and return ``_state_report()``.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def clear_ocp(self) -> None:
        """Clear an over-current protection (OCP) trip on this net."""
        raise NotImplementedError

    @abc.abstractmethod
    def clear_ovp(self) -> None:
        """Clear an over-voltage protection (OVP) trip on this net."""
        raise NotImplementedError

    @abc.abstractmethod
    def ocp(self, value: float | None = None) -> float | None:
        """Set or read over-current protection limit. If `value` is provided, set the OCP limit; otherwise print the current OCP limit and return it."""
        raise NotImplementedError

    @abc.abstractmethod
    def ovp(self, value: float | None = None) -> float | None:
        """Set or read over-voltage protection limit. If `value` is provided, set the OVP limit; otherwise print the current OVP limit and return it."""
        raise NotImplementedError

    def _resolve_channel(self, channel):
        """The channel to act on: the one given, else this net's own channel.

        A channel-less SCPI command (``:OUTP:OCP OFF``) on a multi-output
        supply acts on whichever output is selected on the front panel, not
        on this net's output. The hardware service points the cached driver
        at the calling net's channel (``set_active_channel``) before every
        call, so ``self.channel`` is the right default.
        """
        if channel is None:
            channel = getattr(self, "channel", None)
        return channel

    def disable_ocp(self, channel=None) -> None:
        """Turn over-current protection off, or refuse on an instrument that cannot.

        A uniform name over the drivers' differently-shaped methods, in the
        same way as `clear_ocp`. Setting an OCP limit turns it back on.
        With no ``channel``, acts on this net's channel.
        """
        disable = getattr(self, "disable_overcurrent_protection", None)
        if disable is None:
            raise SupplyBackendError(f"{type(self).__name__} cannot turn OCP off")
        disable(self._resolve_channel(channel))

    def disable_ovp(self, channel=None) -> None:
        """Turn over-voltage protection off, or refuse on an instrument that cannot.

        See `disable_ocp`. Setting an OVP limit turns it back on.
        """
        disable = getattr(self, "disable_overvoltage_protection", None)
        if disable is None:
            raise SupplyBackendError(f"{type(self).__name__} cannot turn OVP off")
        disable(self._resolve_channel(channel))

    def get_full_state(self) -> dict:
        """Get full state including measurements, setpoints, and limits. This is optional and can be overridden by specific drivers."""
        # Default implementation falls back to state()
        return self.state()

    def _state_report(self) -> dict:
        """The dict ``state()`` and ``get_full_state()`` return.

        Called over ``Net.get`` these run in the hardware-service process, so
        their printed report lands in the service log and a script got
        ``None``. Returning ``get_monitor_state()`` (plus ``channel``) gives
        scripts the same structured shape the supply monitor uses. It re-reads
        the instrument; these are interactive getters, not a polling path.
        """
        channel = self._resolve_channel(None)
        report = {'channel': channel}
        report.update(self.get_monitor_state(channel))
        return report

    def output_state(self, channel=None):
        """Whether the output is on: ``True``, ``False``, or ``None`` if unknown.

        What a state REPORT reads. ``output_is_enabled()`` stays a plain bool
        for the drivers' own control flow (restore-after-configure, "enable
        first" guards), and several drivers fold a failed or garbled query into
        ``False`` there. Reported through that, a read that failed is shown as a
        confident "off". This must never do that: a driver whose
        ``output_is_enabled`` swallows errors overrides this with a read that
        can say "unknown". The default covers drivers whose
        ``output_is_enabled`` raises on failure.
        """
        return _safe(lambda: bool(self.output_is_enabled(channel)))

    def get_monitor_states(self, channels) -> dict:
        """``get_monitor_state`` for several channels in ONE call.

        For the /nets/state sweep, which used to read a three-channel supply as
        three ``/invoke`` calls -- three HTTP round trips, three lock
        acquisitions, three ``*IDN?`` liveness probes -- one after another.
        Each channel is still read through ``get_monitor_state``, so a driver's
        non-intrusive override (the Keithley's) is what runs, and a failure
        raises out of the whole call exactly as it would out of one channel's.

        Returns ``{str(channel): state}``; string keys because that is what the
        answer is once it has crossed hardware_service's JSON.
        """
        return {str(ch): self.get_monitor_state(ch) for ch in channels}

    def get_monitor_state(self, channel=None) -> dict:
        """Gather the supply TUI's full monitor state in ONE call.

        The supply WebSocket monitor (box/lager/http_handlers/supply.py)
        previously issued ~12 separate hardware_service ``/invoke`` calls
        per poll tick, each taking and releasing the per-device lock.
        Composing the same queries here means one ``/invoke`` — and one
        lock acquisition — per tick, so interactive TUI commands are not
        starved behind monitor traffic on slow instruments.

        The returned keys match the ``supply_state_update`` wire shape
        (minus ``netname``/``channel``, which the monitor adds).

        Drivers for mode-sensitive instruments (e.g. the Keithley 2281S,
        whose supply function shares hardware with a battery function)
        should override this with a non-intrusive implementation that
        never enforces or switches the instrument mode.

        With no ``channel``, reads this net's channel.
        """
        channel = self._resolve_channel(channel)
        # Liveness probe — deliberately NOT swallowed (mirrors the Keithley
        # overrides). If the cached pyvisa session is stale (instrument
        # power-cycled / USB re-enumerated), this raises a session/ENODEV
        # error that propagates to the hardware service's /invoke handler,
        # which evicts the stale session, reconnects, and retries this call
        # on a fresh session. Without it the _safe-guarded reads below would
        # return defaults forever and the stale session would never be
        # evicted. *IDN? is read-only and valid in any instrument mode.
        _probe = getattr(self, "instr", None)
        if _probe is not None:
            try:
                _probe.query("*IDN?", check_errors=False)
            except TypeError:
                # raw pyvisa resource without the check_errors kwarg
                _probe.query("*IDN?")

        # Every field read is individually _safe-guarded: one failing query
        # (unsupported SCPI on a given firmware, a transient bus error) costs
        # only that field, never the whole gather.
        #
        # Measurements fall back to None, not 0.0. A failed read is not a
        # reading of zero, and rendering it as one is indistinguishable from a
        # genuinely idle rail. None reaches the operator as "n/a".
        limits = _safe(lambda: self.get_channel_limits(channel), {}) or {}
        return {
            'voltage': _safe(lambda: float(self.measure_voltage(channel))),
            'current': _safe(lambda: float(self.measure_current(channel))),
            'power': _safe(lambda: float(self.measure_power(channel))),
            'enabled': self.output_state(channel),
            'mode': _safe(lambda: self.get_output_mode(channel), 'CV')
                    if hasattr(self, 'get_output_mode') else 'CV',
            'voltage_set': _safe(lambda: float(self.get_channel_voltage(source=channel))),
            'current_set': _safe(lambda: float(self.get_channel_current(source=channel))),
            'voltage_max': _safe(lambda: limits.get('voltage_max', 0), 0),
            'current_max': _safe(lambda: limits.get('current_max', 0), 0),
            'ocp_limit': _safe(lambda: float(self.get_overcurrent_protection_value(channel))),
            'ocp_tripped': _safe(lambda: self.overcurrent_protection_is_tripped(channel)),
            'ovp_limit': _safe(lambda: float(self.get_overvoltage_protection_value(channel))),
            'ovp_tripped': _safe(lambda: self.overvoltage_protection_is_tripped(channel)),
        }
