# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Electronic load CLI commands.

Usage:
    lager eload                     -> lists electronic load nets
    lager eload [NET_NAME] cc 0.5    -> set constant current to 0.5A
    lager eload [NET_NAME] cv 12.0   -> set constant voltage to 12V
    lager eload [NET_NAME] cr 100    -> set constant resistance to 100 ohms
    lager eload [NET_NAME] cp 10     -> set constant power to 10W
    lager eload [NET_NAME] enable    -> turn the load input on
    lager eload [NET_NAME] disable   -> turn the load input off
    lager eload [NET_NAME] range low -> set the current range (GW Instek PEL-3000)
    lager eload [NET_NAME] von 2.5 --no-latch -> set Von (GW Instek PEL-3000)
    lager eload [NET_NAME] state     -> display electronic load state
"""
from __future__ import annotations

import json
import math

import click
from ...output import json_flag_default

from ...core.net_group import NetGroup
# Import consolidated helpers from cli.core.net_helpers
from ...core.net_helpers import (
    reply_object,
    require_netname,
    resolve_box,
    group_box,
    resolve_box_locked,
    validate_net_exists,
    display_nets,
    post_net_command,
    reading_float,
    NET_ROLES,
)
from ...context import get_default_net
from ...output import confirm


ELOAD_ROLE = NET_ROLES["eload"]  # "eload"

# Electronic load range limits (based on common equipment like Rigol DL3021)
# These are reasonable defaults that can be adjusted for specific equipment
ELOAD_LIMITS = {
    "cc": {"min": 0, "max": 40, "unit": "A", "name": "current"},      # Constant Current
    "cv": {"min": 0, "max": 150, "unit": "V", "name": "voltage"},     # Constant Voltage
    "cr": {"min": 0.03, "max": 10000, "unit": "ohms", "name": "resistance"},  # Constant Resistance (min ~30mOhm)
    "cp": {"min": 0, "max": 200, "unit": "W", "name": "power"},       # Constant Power
    "von": {"min": 0, "max": 150, "unit": "V", "name": "Von"},
}

_MODE_META = {
    "cc": ("CC", "current", "A"),
    "cv": ("CV", "voltage", "V"),
    "cr": ("CR", "resistance", "Ω"),
    "cp": ("CP", "power", "W"),
}


def _validate_eload_value(ctx, mode, value):
    """Validate electronic load value is within acceptable range."""
    if value is None:
        return  # Read operation, no validation needed

    limits = ELOAD_LIMITS.get(mode)
    if not limits:
        return

    if not math.isfinite(value):
        click.secho(f"Error: {limits['name'].title()} must be a finite number, got {value}",
                    fg='red', err=True)
        ctx.exit(1)

    if value < limits["min"]:
        click.secho(
            f"Error: {limits['name'].title()} must be >= {limits['min']} {limits['unit']}, got {value}",
            fg='red', err=True
        )
        if mode == "cr" and value == 0:
            click.echo("Note: Resistance cannot be 0 (0 ohms causes infinite current)", err=True)
        ctx.exit(1)

    if value > limits["max"]:
        click.secho(
            f"Error: {limits['name'].title()} must be <= {limits['max']} {limits['unit']}, got {value}",
            fg='red', err=True
        )
        click.echo(f"This limit protects equipment from damage. Check your equipment specs.", err=True)
        ctx.exit(1)


def _format_mode_result(mode: str, value: float, *, is_set: bool) -> str:
    """Human-readable one-liner for cc/cv/cr/cp set/read (matches old impl)."""
    mode_name, field, unit = _MODE_META[mode]
    label = field.title()
    parts = [f"Mode: {mode_name}"]
    if is_set or mode_name:
        parts.append(f"{label}: {value} {unit}")
    return ", ".join(parts)


def _print_mode_result(mode: str, value: float, *, is_set: bool) -> None:
    click.secho(_format_mode_result(mode, value, is_set=is_set), fg="green")


def _print_eload_state(state: dict) -> None:
    """Multi-line state block matching rigol_dl3021.print_state()."""
    input_state = {True: "Enabled", False: "Disabled"}.get(
        state.get("input_enabled"), "Unknown")
    mode = state.get("mode", "?")

    click.secho("Electronic Load State:", fg="green")
    click.secho(f"  Mode: {mode}", fg="green")
    click.secho(f"  Input: {input_state}", fg="green")
    click.secho(
        f"  Measured Voltage: {state['measured_voltage']:.3f} V", fg="green")
    click.secho(
        f"  Measured Current: {state['measured_current']:.3f} A", fg="green")
    click.secho(
        f"  Measured Power: {state['measured_power']:.3f} W", fg="green")

    # A PEL-3000 in a +CV mode reports CCCV, CRCV or CPCV.
    base_mode = str(mode)[:2]
    if base_mode == "CC" and "current_setting" in state:
        click.secho(
            f"  Current Setting: {state['current_setting']:.3f} A", fg="green")
    elif base_mode == "CV" and "voltage_setting" in state:
        click.secho(
            f"  Voltage Setting: {state['voltage_setting']:.3f} V", fg="green")
    elif base_mode == "CR" and "resistance_setting" in state:
        click.secho(
            f"  Resistance Setting: {state['resistance_setting']:.3f} Ω",
            fg="green")
    elif base_mode in ("CW", "CP") and "power_setting" in state:
        click.secho(
            f"  Power Setting: {state['power_setting']:.3f} W", fg="green")

    # Reported only by loads whose driver reads them (the GW Instek PEL-3000).
    if state.get("von") is not None:
        click.secho(f"  Von: {state['von']:.3f} V", fg="green")
    if "protection" in state:
        tripped = state.get("protection") or []
        click.secho(f"  Protection: {', '.join(tripped) or 'None'}",
                    fg="red" if tripped else "green")


def _locked_box(ctx, box):
    """Resolve and lock the target box: the subcommand's --box, else the group's."""
    return resolve_box_locked(ctx, group_box(ctx, box), 'eload')


def _run_eload(ctx, box_ip, netname, mode, value, as_json=False):
    """Drive an e-load mode via the box's :9000 /net/command endpoint.

    ``value`` present -> set that mode's setpoint; absent -> read it back.
    """
    params = {}
    if value is not None:
        params["value"] = value
    result = post_net_command(ctx, box_ip, netname, mode, role="eload",
                              quiet=True, **params)
    setpoint = reading_float(result.get("value"), netname,
                             f"{_MODE_META[mode][1]} setpoint")

    if as_json:
        mode_name, field, _ = _MODE_META[mode]
        click.echo(json.dumps({
            "netname": netname,
            "mode": mode_name,
            field: setpoint,
            "action": "set" if value is not None else "read",
        }))
    else:
        _print_mode_result(mode, setpoint, is_set=value is not None)


# ---------- CLI ----------

@click.group(cls=NetGroup, invoke_without_command=True)
@click.argument('netname', required=False, metavar="[NET_NAME]")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def eload(ctx, netname, box):
    """Control electronic load settings and modes"""
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'eload')

    if netname is not None:
        ctx.obj.netname = netname

    # If no subcommand and no netname, list nets
    if ctx.invoked_subcommand is None:
        # Listing only reads saved nets, so it proceeds under another holder's lock.
        resolved_box = resolve_box(ctx, box, read_only=True)
        display_nets(ctx, resolved_box, None, ELOAD_ROLE, "electronic load")


eload.net_examples = [
    "lager eload eload1 cc 0.5 --box <BOX>",
    "lager eload eload1 cv 3.3 --box <BOX>",
    "lager eload eload1 enable --box <BOX>",
    "lager eload eload1 range low --box <BOX>",
    "lager eload eload1 von 2.5 --no-latch --box <BOX>",
    "lager eload eload1 state --box <BOX>",
    "lager eload eload1 cc 0.5 --json --box <BOX>",
    "lager eload --box <BOX>                (list electronic load nets)",
]


def _mode_options(func):
    func = click.option("--json", "as_json", is_flag=True, default=json_flag_default,
                        help="Emit a machine-readable JSON object instead of formatted text")(func)
    func = click.option("--box", required=False, help="Lager Box name or IP")(func)
    return func


@eload.command()
@click.argument('value', required=False, type=float)
@_mode_options
@click.pass_context
def cc(ctx, value, box, as_json):
    """Set (or read) constant current mode in amps (A)"""
    _validate_eload_value(ctx, "cc", value)
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    _run_eload(ctx, resolved_box, netname, "cc", value, as_json)


@eload.command()
@click.argument('value', required=False, type=float)
@_mode_options
@click.pass_context
def cv(ctx, value, box, as_json):
    """Set (or read) constant voltage mode in volts (V)"""
    _validate_eload_value(ctx, "cv", value)
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    _run_eload(ctx, resolved_box, netname, "cv", value, as_json)


@eload.command()
@click.argument('value', required=False, type=float)
@_mode_options
@click.pass_context
def cr(ctx, value, box, as_json):
    """Set (or read) constant resistance mode in ohms"""
    _validate_eload_value(ctx, "cr", value)
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    _run_eload(ctx, resolved_box, netname, "cr", value, as_json)


@eload.command()
@click.argument('value', required=False, type=float)
@_mode_options
@click.pass_context
def cp(ctx, value, box, as_json):
    """Set (or read) constant power mode in watts (W)"""
    _validate_eload_value(ctx, "cp", value)
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    _run_eload(ctx, resolved_box, netname, "cp", value, as_json)


def _switch_input(ctx, box, yes, as_json, action):
    """Turn the load input on (action "enable") or off ("disable")."""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    # Check the net before asking, so a missing net exits 3.
    if validate_net_exists(ctx, resolved_box, netname, ELOAD_ROLE) is None:
        return
    confirm(f"{action.title()} the load input?", default=False, yes=yes,
            err=as_json or None)
    result = post_net_command(ctx, resolved_box, netname, action,
                              role="eload", quiet=True)
    if as_json:
        click.echo(json.dumps({
            "netname": netname,
            "action": action,
            "input_enabled": action == "enable",
        }))
    else:
        click.secho(result.get("message") or f"Input {action}d", fg="green")


@eload.command()
@click.option("--yes", is_flag=True, help="Confirm the action without prompting")
@_mode_options
@click.pass_context
def enable(ctx, box, yes, as_json):
    """Turn the load input on"""
    _switch_input(ctx, box, yes, as_json, "enable")


@eload.command()
@click.option("--yes", is_flag=True, help="Confirm the action without prompting")
@_mode_options
@click.pass_context
def disable(ctx, box, yes, as_json):
    """Turn the load input off"""
    _switch_input(ctx, box, yes, as_json, "disable")


@eload.command("range")
@click.argument("value", required=False, metavar="[high|low]",
                type=click.Choice(["high", "mid", "low"], case_sensitive=False))
@_mode_options
@click.pass_context
def current_range(ctx, value, box, as_json):
    """Set (or read) the current range (GW Instek PEL-3000)"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    params = {"value": value.upper()} if value is not None else {}
    result = post_net_command(ctx, resolved_box, netname, "range",
                              role="eload", quiet=True, **params)
    reply = reply_object(result, "range", netname)
    setting = reading_float(reply.get("current_setting"), netname,
                            "CC setpoint")
    if as_json:
        click.echo(json.dumps({
            "netname": netname,
            "current_range": reply.get("current_range"),
            "current_setting": setting,
            "action": "set" if value is not None else "read",
        }))
    else:
        click.secho(f"Current range: {reply.get('current_range')}", fg="green")
        # Each range keeps its own setpoint, so a change can bring back an old one.
        click.secho(f"CC setting in this range: {setting} A", fg="green")


@eload.command()
@click.argument("value", required=False, type=float)
@click.option("--latch/--no-latch", default=None,
              help="Keep sinking after the input falls below Von (--latch), or stop (--no-latch)")
@_mode_options
@click.pass_context
def von(ctx, value, latch, box, as_json):
    """Set (or read) Von in volts, the input voltage at which the load starts to sink (GW Instek PEL-3000)"""
    _validate_eload_value(ctx, "von", value)
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    params = {}
    if value is not None:
        params["value"] = value
    if latch is not None:
        params["latch"] = latch
    result = post_net_command(ctx, resolved_box, netname, "von",
                              role="eload", quiet=True, **params)
    reply = reply_object(result, "von", netname)
    volts = reading_float(reply.get("von"), netname, "Von")
    if as_json:
        click.echo(json.dumps({
            "netname": netname,
            "von": volts,
            "von_latch": reply.get("von_latch"),
            "action": "set" if params else "read",
        }))
    else:
        latch_text = {True: "on", False: "off"}.get(reply.get("von_latch"), "unknown")
        click.secho(f"Von: {volts} V, latch {latch_text}", fg="green")


@eload.command()
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Emit a machine-readable JSON object instead of formatted text")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def state(ctx, box, as_json):
    """Display electronic load state"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "eload")
    result = post_net_command(ctx, resolved_box, netname, "state",
                              role="eload", quiet=True)
    load_state = reply_object(result, "state", netname)

    if as_json:
        click.echo(json.dumps({"netname": netname, **load_state}))
    else:
        _print_eload_state(load_state)
