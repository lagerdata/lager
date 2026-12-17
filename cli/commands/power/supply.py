# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    Supply commands (local nets; Rigol DP800 friendly)

    Usage:
      lager supply                    -> lists only supply nets
      lager supply [NET_NAME] voltage  -> set/read voltage on that net
      lager supply [NET_NAME] current  -> set/read current on that net
      lager supply [NET_NAME] enable
      lager supply [NET_NAME] disable
      lager supply [NET_NAME] state
      lager supply [NET_NAME] clear-ocp
      lager supply [NET_NAME] clear-ovp
      lager supply [NET_NAME] set
"""
from __future__ import annotations

import asyncio

import click
from ...output import json_flag_default
from click.exceptions import Abort, Exit

from ...core.net_group import NetGroup
from ...core.param_types import FINITE_FLOAT
# Import consolidated helpers from cli.core.net_helpers
from ...core.net_helpers import (
    bench_fault_details,
    box_command_error,
    die_bench_fault,
    require_netname,
    resolve_box,
    group_box,
    resolve_box_locked,
    validate_net_exists,
    display_nets,
    echo_box_request_failure,
    json_object,
    validate_positive_parameters,
    validate_protection_limits,
    parse_value_with_negatives,
    NET_HTTP_PORT,
    NET_ROLES,
)
from ...context import get_default_net
from ...output import confirm


SUPPLY_ROLE = NET_ROLES["power_supply"]  # "power-supply"

# Typical power supply limits (conservative, works for most bench supplies)
MAX_VOLTAGE = 100.0   # Volts - most bench supplies are <=60V, but some go higher
MAX_CURRENT = 30.0    # Amps - typical bench supply limit
MAX_OVP = 110.0       # OVP can be slightly higher than max output
MAX_OCP = 33.0        # OCP can be slightly higher than max output


def _validate_supply_limits(ctx, voltage=None, current=None, ovp=None, ocp=None):
    """Validate power supply values are within safe limits."""
    if voltage is not None and voltage > MAX_VOLTAGE:
        click.secho(
            f"Error: Voltage {voltage}V exceeds maximum limit of {MAX_VOLTAGE}V",
            fg='red', err=True
        )
        click.secho("  Most bench power supplies are limited to 30-60V.", err=True)
        click.secho("  Check your equipment specifications before proceeding.", err=True)
        ctx.exit(1)

    if current is not None and current > MAX_CURRENT:
        click.secho(
            f"Error: Current {current}A exceeds maximum limit of {MAX_CURRENT}A",
            fg='red', err=True
        )
        click.secho("  Most bench power supplies are limited to 3-10A.", err=True)
        click.secho("  Check your equipment specifications before proceeding.", err=True)
        ctx.exit(1)

    if ovp is not None and ovp > MAX_OVP:
        click.secho(
            f"Error: OVP {ovp}V exceeds maximum limit of {MAX_OVP}V",
            fg='red', err=True
        )
        ctx.exit(1)

    if ocp is not None and ocp > MAX_OCP:
        click.secho(
            f"Error: OCP {ocp}A exceeds maximum limit of {MAX_OCP}A",
            fg='red', err=True
        )
        ctx.exit(1)


# ---------- Supply-specific backend runner ----------

def _run_backend(ctx, box, action: str, *, as_json: bool = False, **params):
    """Drive the power supply over the box's warm HTTP endpoint.

    Posts to :9000/supply/command, which shares the instrument connection with
    an active TUI session when one exists and otherwise drives the cached driver
    in-process. There is no :5000 script-upload fallback.

    ``box`` is the already-resolved box IP (callers pass resolve_box(...)).
    """
    import requests

    from ...gateway_auth import auth_headers_for_box
    from ...box_storage import _check_gateway

    netname = params.get("netname") or getattr(ctx.obj, "netname", None)
    url = f"http://{box}:{NET_HTTP_PORT}/supply/command"
    payload = {"netname": netname, "action": action, "params": params}

    from ...errors import LagerError, connection_error
    from ...output import emit, wants_json
    as_json = wants_json(as_json)

    try:
        response = requests.post(url, json=payload, timeout=10,
                                 headers=auth_headers_for_box(box))
        response = _check_gateway(response, box)
    except (requests.ConnectionError, requests.Timeout) as e:
        if as_json:
            raise connection_error(e, host=box)
        echo_box_request_failure(box, e, timeout=10)
        raise SystemExit(1)
    except requests.RequestException as e:
        if as_json:
            raise LagerError(f"supply request to box failed: {e}")
        click.secho(f"Error: supply request to box failed: {e}", fg='red', err=True)
        raise SystemExit(1)

    result = json_object(response)
    if result is None:
        problem = (f"box returned a reply that is not a JSON object "
                   f"(HTTP {response.status_code}).")
        if as_json:
            raise LagerError(problem)
        click.secho(f"Error: {problem}", fg='red', err=True)
        raise SystemExit(1)

    if response.status_code == 200 and result.get('success'):
        message = result.get('message', 'Command executed')
        if as_json:
            # `state` is the structured read the box sends for the state
            # action (voltage/current set and measured, limits, enabled).
            emit({'net': netname, 'action': action, 'message': message,
                  'state': result.get('state')})
            return
        click.echo(f"[OK] {message}")
        return

    from ...agent.policy import die_if_refused
    die_if_refused(result)
    fault = bench_fault_details(response.status_code, result)
    if fault is not None:
        die_bench_fault(str(result.get('error') or 'supply command failed'), fault,
                        netname=netname, box=box)

    error = box_command_error(
        result, response.status_code, '/supply/command',
        f"supply command failed (HTTP {response.status_code})")
    if as_json:
        raise LagerError(str(error))
    click.secho(f"Error: {error}", fg='red', err=True)
    raise SystemExit(1)


def _locked_box(ctx, box):
    """Resolve and lock the target box: the subcommand's --box, else the group's."""
    return resolve_box_locked(ctx, group_box(ctx, box), 'supply')


# ---------- CLI ----------

@click.group(cls=NetGroup, invoke_without_command=True)
@click.argument("NETNAME", required=False, metavar="[NET_NAME]")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def supply(ctx, box, netname):
    """Control power supply voltage and current"""
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'power_supply')

    if netname is not None:
        ctx.obj.netname = netname

    if ctx.invoked_subcommand is None:
        # Listing only reads saved nets, so it proceeds under another holder's lock.
        resolved_box = resolve_box(ctx, box, read_only=True)
        display_nets(ctx, resolved_box, None, SUPPLY_ROLE, "power supply")


supply.net_examples = [
    "lager supply supply1 voltage 3.3 --box <BOX>",
    "lager supply supply1 current 0.5 --box <BOX>",
    "lager supply supply1 enable --box <BOX>",
    "lager supply supply1 state --box <BOX>",
    "lager supply --box <BOX>               (list supply nets)",
]


@supply.command()
@click.argument("VALUE", required=False, callback=parse_value_with_negatives)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--ocp", required=False, type=FINITE_FLOAT, help="Over-current protection limit in amps (A)")
@click.option("--ovp", required=False, type=FINITE_FLOAT, help="Over-voltage protection limit in volts (V)")
@click.option("--yes", is_flag=True, default=False, help="Confirm the action without prompting")
def voltage(ctx, box, value, ocp, ovp, yes):
    """Set (or read) voltage in volts (V)"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")

    # Validate net exists BEFORE prompting for confirmation
    if validate_net_exists(ctx, resolved_box, netname, SUPPLY_ROLE) is None:
        return  # Error already displayed

    # Validate positive values and protection limits at CLI level
    validate_positive_parameters(voltage=value, ocp=ocp, ovp=ovp)
    validate_protection_limits(voltage=value, ovp=ovp)

    # Validate upper bounds
    _validate_supply_limits(ctx, voltage=value, ovp=ovp, ocp=ocp)

    if value is not None:
        confirm(f"Set voltage to {value} V?", default=False, yes=yes)

    _run_backend(
        ctx, resolved_box,
        action="voltage",
        netname=netname,
        value=value,
        ocp=ocp,
        ovp=ovp,
    )


@supply.command()
@click.argument("VALUE", required=False, callback=parse_value_with_negatives)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--ocp", required=False, type=FINITE_FLOAT, help="Over-current protection limit in amps (A)")
@click.option("--ovp", required=False, type=FINITE_FLOAT, help="Over-voltage protection limit in volts (V)")
@click.option("--yes", is_flag=True, default=False, help="Confirm the action without prompting")
def current(ctx, box, value, ocp, ovp, yes):
    """Set (or read) current in amps (A)"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")

    # Validate net exists BEFORE prompting for confirmation
    if validate_net_exists(ctx, resolved_box, netname, SUPPLY_ROLE) is None:
        return  # Error already displayed

    # Validate positive values and protection limits at CLI level
    validate_positive_parameters(current=value, ocp=ocp, ovp=ovp)
    validate_protection_limits(current=value, ocp=ocp)

    # Validate upper bounds
    _validate_supply_limits(ctx, current=value, ovp=ovp, ocp=ocp)

    if value is not None:
        confirm(f"Set current to {value} A?", default=False, yes=yes)

    _run_backend(
        ctx, resolved_box,
        action="current",
        netname=netname,
        value=value,
        ocp=ocp,
        ovp=ovp,
    )


@supply.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Confirm the action without prompting")
def disable(ctx, box, yes):
    """Disable supply output"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")
    # Check the net before asking, so a missing net exits 3 rather than
    # asking a question about a net that is not there.
    if validate_net_exists(ctx, resolved_box, netname, SUPPLY_ROLE) is None:
        return
    confirm("Disable Net?", default=False, yes=yes)
    _run_backend(ctx, resolved_box, action="disable", netname=netname)


@supply.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Confirm the action without prompting")
def enable(ctx, box, yes):
    """Enable supply output"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")
    # Check the net before asking, so a missing net exits 3 rather than
    # asking a question about a net that is not there.
    if validate_net_exists(ctx, resolved_box, netname, SUPPLY_ROLE) is None:
        return
    confirm("Enable Net?", default=False, yes=yes)
    _run_backend(ctx, resolved_box, action="enable", netname=netname)


@supply.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the state as one JSON object.')
def state(ctx, box, as_json):
    """Read power state"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")
    _run_backend(ctx, resolved_box, action="state", netname=netname, as_json=as_json)


@supply.command(name="set")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def set_mode(ctx, box):
    """
        Set power supply mode
    """
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")
    _run_backend(ctx, resolved_box, action="set_mode", netname=netname)


@supply.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def clear_ovp(ctx, box):
    """Clear over-voltage protection trip condition"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")
    _run_backend(ctx, resolved_box, action="clear_ovp", netname=netname)


@supply.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def clear_ocp(ctx, box):
    """Clear over-current protection trip condition"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")
    _run_backend(ctx, resolved_box, action="clear_ocp", netname=netname)


@supply.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def tui(ctx, box):
    """Launch interactive supply control TUI"""
    resolved_box = _locked_box(ctx, box)
    netname = require_netname(ctx, "supply")

    # Must be the RESOLVED box: validate_net_exists lists nets over
    # http://<box>:9000, and a saved name like "bench-1" is not DNS-resolvable,
    # so passing the raw --box value made every listing fail and reported the
    # net as missing rather than the box as unreachable.
    if validate_net_exists(ctx, resolved_box, netname, SUPPLY_ROLE) is None:
        return  # Error already displayed

    try:
        # Import from the original supply location for TUI
        from ...supply.supply_tui import SupplyTUI
        app = SupplyTUI(ctx, netname, resolved_box, resolved_box)
        asyncio.run(app.run_async())
        # If the TUI exited because of an error, surface it to the user now —
        # the in-app log pane was inside the alt-screen and is no longer visible.
        exit_error = getattr(app, 'exit_error', None)
        if exit_error:
            click.secho(f"Error: {exit_error}", fg='red', err=True)
            ctx.exit(1)
    except ImportError as e:
        click.secho("Error: TUI dependencies not available", fg='red', err=True)
        click.secho(f"Missing module: {e.name if hasattr(e, 'name') else str(e)}", err=True)
        click.secho("Install with: pip install textual", err=True)
        ctx.exit(1)
    except ConnectionRefusedError:
        click.secho(f"Error: Cannot connect to box '{resolved_box}'", fg='red', err=True)
        click.secho("The box service can be down.", err=True)
        click.secho(f"Check connectivity with: lager hello --box {box or resolved_box}", err=True)
        ctx.exit(1)
    except OSError as e:
        error_str = str(e).lower()
        if 'resource busy' in error_str or 'device or resource busy' in error_str:
            click.secho("Error: Power supply is already in use", fg='red', err=True)
            click.secho("Another TUI session or process can hold this supply.", err=True)
            click.secho("Close other sessions and try again.", err=True)
        elif 'no route to host' in error_str:
            click.secho(f"Error: Cannot reach box '{resolved_box}'", fg='red', err=True)
            click.secho("Check your VPN/Tailscale connection.", err=True)
        else:
            click.secho(f"Error: {e}", fg='red', err=True)
        ctx.exit(1)
    except (Exit, Abort):
        raise
    except KeyboardInterrupt:
        # User pressed Ctrl+C, exit gracefully
        click.echo("\nTUI closed.")
    except Exception as e:
        click.secho(f"Error: TUI failed: {e}", fg='red', err=True)
        click.secho("Troubleshooting tips:", err=True)
        click.secho(f"  1. Check box connectivity: lager hello --box {box or resolved_box}", err=True)
        click.secho(f"  2. Check the net exists: lager supply --box {box or resolved_box}", err=True)
        click.secho(f"  3. Check power supply is connected to box", err=True)
        ctx.exit(1)
