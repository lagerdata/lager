# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    USB hub commands

    Migrated to cli/commands/communication/ and refactored to use
    consolidated helpers from cli.core.net_helpers.

    Usage:
      lager usb                          -> lists USB nets
      lager usb [NET_NAME] enable         -> enable USB port
      lager usb [NET_NAME] disable        -> disable USB port
      lager usb [NET_NAME] toggle         -> toggle USB port
      lager usb [NET_NAME] state          -> read port power state
      lager usb [NET_NAME] cycle          -> power-cycle (off, wait, on)
      lager usb [NET_NAME] recover        -> re-power after an interrupted command
"""
from __future__ import annotations

import click

# Import consolidated helpers from cli.core.net_helpers
from ...core.net_group import NetGroup
from ...core.param_types import FINITE_FLOAT
from ...core.net_helpers import (
    require_netname,
    resolve_box,
    group_box,
    resolve_box_locked,
    list_nets_by_role,
    display_nets_table,
    validate_net_exists,
    box_command_error,
    NET_HTTP_PORT,
)
from ...context import get_default_net
from ...output import json_flag_default, wants_json

_JSON_HELP = "Emit a machine-readable JSON object instead of formatted text"


USB_ROLE = "usb"


def _validate_usb_net(ctx: click.Context, box: str, net_name: str) -> dict | None:
    """
    Validate that the USB net exists before executing command.

    Returns the net record if found, or None if not found (after displaying error).
    """
    return validate_net_exists(ctx, box, net_name, USB_ROLE)


def _display_usb_nets(ctx: click.Context, box: str) -> None:
    """Display USB nets in a table."""
    nets = list_nets_by_role(ctx, box, USB_ROLE)
    display_nets_table(nets, empty_message="No USB nets found on this box.")


# Must exceed the box's own worst case for /usb/command, or the box's
# structured errors are undeliverable by construction: the client gives up
# before the answer it is waiting for exists. The handler's bounds are
# additive — up to `_USB_LOCK_TIMEOUT_S` (10s) queueing on the process-wide
# hub lock, then up to `HUB_OP_TIMEOUT_S` (30s) in the driver deadline — so a
# wedged hub answers 504 at ~40s. A 30s client timeout turned that into a
# transport error, which reads as "the box is unreachable" and hides both the
# real diagnosis and the fact that the box already scheduled its own recovery.
# Raise this if either box-side bound grows.
_USB_COMMAND_TIMEOUT_S = 45


def _device_did_not_return(result: dict) -> bool:
    """True when a cycle's device was watched for and did not come back.

    A box from before `outcome` existed still sends `reconnected: false` for
    that case. The two other results that confirm nothing -- no device on
    the port, and a USB topology the box could not read -- are not failures:
    their messages already say re-enumeration was not confirmed.
    """
    if 'outcome' in result:
        return result['outcome'] == 'not_reconnected'
    return result.get('reconnected') is False


def _invoke_remote(
    ctx: click.Context,
    net_name: str,
    target_box: str,
    command: str,
    off_time: float | None = None,
    as_json: bool = False,
) -> None:
    """Send a USB hub command over the box's warm HTTP endpoint (:9000/usb/command).

    The handler invokes the cached hub driver inside the long-lived Flask
    process (mirrors `lager supply`/`battery`) — there is no :5000 script-upload
    fallback. Any failure surfaces a clear error and exits non-zero.
    """
    import requests

    # target_box is already the resolved IP (see usb() below); no re-resolve.
    from ...gateway_auth import auth_headers_for_box
    from ...box_storage import _check_gateway
    from ...core.net_helpers import (
        _NET_COMMAND_STATUS_EXIT, bench_fault_details, box_request_failure, die_bench_fault,
    )
    from ...errors import die
    from ...output import echo_json, emit
    from ... import exit_codes

    # Every failure goes through die(): "Error: ..." on a terminal, the JSON
    # envelope in JSON mode, and an exit code that names the failure.
    url = f"http://{target_box}:{NET_HTTP_PORT}/usb/command"
    payload = {"netname": net_name, "action": command}
    if off_time is not None:
        payload["off_time"] = off_time
    try:
        resp = requests.post(
            url,
            json=payload,
            timeout=_USB_COMMAND_TIMEOUT_S,
            headers=auth_headers_for_box(target_box),
        )
        resp = _check_gateway(resp, target_box)
    except (requests.ConnectionError, requests.Timeout) as e:
        problem, code = box_request_failure(
            target_box, e, timeout=_USB_COMMAND_TIMEOUT_S)
        die(problem, exit_code=code)
    except requests.RequestException as e:
        die(f"USB request to box failed: {e}", exit_code=exit_codes.UNREACHABLE)

    try:
        result = resp.json()
    except ValueError:
        die(f"box returned a non-JSON response (HTTP {resp.status_code}).")
    if not isinstance(result, dict):
        die(f"box returned an unexpected response (HTTP {resp.status_code}).")

    if resp.status_code == 200 and result.get('success'):
        message = result.get('message') or f"USB port '{net_name}' {command}d"
        if command == 'cycle' and _device_did_not_return(result):
            # The power cycle itself worked; what the caller needed did not.
            die(message, fixes=[f"lager usb {net_name} state --box {target_box}"])
        out = {"netname": net_name, "action": command}
        out.update({k: v for k, v in result.items() if k != 'success'})
        out["message"] = message
        if as_json:
            echo_json(out)
        else:
            emit(out, lambda _: click.echo(f"[OK] {message}"))
        return

    from ...agent.policy import die_if_refused
    die_if_refused(result)
    fault = bench_fault_details(resp.status_code, result)
    if fault is not None:
        die_bench_fault(str(result.get('error') or 'USB command failed'), fault,
                        netname=net_name, box=target_box)

    error = box_command_error(
        result, resp.status_code, '/usb/command',
        f'USB command failed (HTTP {resp.status_code})')
    if resp.status_code == 404 and 'success' not in result:
        # Flask's own 404: this box image has no /usb/command route.
        code = exit_codes.NOT_SUPPORTED
    else:
        code = _NET_COMMAND_STATUS_EXIT.get(resp.status_code, exit_codes.FAILURE)
    die(error, cause=result.get('reason_detail') or None, exit_code=code)


class _UsbGroup(NetGroup):
    """``NetGroup`` that also takes the group's ``--json`` after the net name.

    A Click group stops reading its own options at its first positional, so
    ``lager usb usb3 --json state`` handed ``--json`` to the group as a
    command name ("No such command '--json'"). Moving the flag ahead of the
    net name makes it the group's flag, as in ``lager usb --json usb3 state``.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        i = self._first_positional(args)
        if i is not None and i + 1 < len(args) and args[i + 1] == "--json":
            args = [*args[:i], "--json", args[i], *args[i + 2:]]
        return super().parse_args(ctx, args)


@click.group(name="usb", cls=_UsbGroup, invoke_without_command=True)
@click.argument("NETNAME", required=False, metavar="[NET_NAME]")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def usb(ctx, netname, box, as_json):
    """Control programmable USB hub ports"""
    # The group's --json switches the process to JSON mode, so the
    # subcommand's own --json default (evaluated after this callback) is on.
    wants_json(as_json)
    # Use provided netname, or fall back to the configured default
    if netname is None:
        netname = get_default_net(ctx, 'usb')

    if netname is not None:
        ctx.obj.netname = netname

    # No subcommand → list available USB nets
    if ctx.invoked_subcommand is None:
        # Listing only reads saved nets, so it proceeds under another holder's lock.
        resolved_box = resolve_box(ctx, box, read_only=True)
        _display_usb_nets(ctx, resolved_box)


def _run_usb_action(ctx, box, action: str, off_time: float | None = None,
                    as_json: bool = False) -> None:
    """Shared body for the enable/disable/toggle/state/cycle/recover subcommands."""
    netname = require_netname(ctx, "usb")
    # The subcommand's --box, else the group's (`lager usb --box B NET ...`).
    resolved_box = resolve_box_locked(ctx, group_box(ctx, box), 'usb')

    # Validate net exists before invoking remote command
    if _validate_usb_net(ctx, resolved_box, netname) is None:
        return  # Error already displayed

    _invoke_remote(ctx, netname, resolved_box, action, off_time, as_json=as_json)


@usb.command()
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def enable(ctx, box, as_json):
    """Enable USB port (power on)"""
    _run_usb_action(ctx, box, "enable", as_json=as_json)


@usb.command()
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def disable(ctx, box, as_json):
    """Disable USB port (power off)"""
    _run_usb_action(ctx, box, "disable", as_json=as_json)


@usb.command()
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def toggle(ctx, box, as_json):
    """Toggle USB port power on/off"""
    _run_usb_action(ctx, box, "toggle", as_json=as_json)


@usb.command()
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def state(ctx, box, as_json):
    """Show whether the USB port is enabled or disabled (read-only)"""
    _run_usb_action(ctx, box, "state", as_json=as_json)


@usb.command()
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option(
    "--off-time", type=FINITE_FLOAT, default=None, metavar="SECONDS",
    help="How long to hold the port unpowered (default 1.0, range 0.5-10). "
         "Too short a time lets a DUT warm-start instead of cold-booting.",
)
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def cycle(ctx, box, off_time, as_json):
    """Power-cycle the USB port (off, wait, on) to cold-boot the device"""
    _run_usb_action(ctx, box, "cycle", off_time, as_json=as_json)


@usb.command()
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help=_JSON_HELP)
@click.pass_context
def recover(ctx, box, as_json):
    """Restore power after an interrupted command left a port unpowered"""
    _run_usb_action(ctx, box, "recover", as_json=as_json)


usb.net_examples = [
    "lager usb usb1 enable --box <BOX>",
    "lager usb usb1 toggle --box <BOX>",
    "lager usb usb1 state --box <BOX>   (read-only: enabled/disabled)",
    "lager usb usb1 cycle --box <BOX>   (power-cycle to cold-boot the device)",
    "lager usb usb1 cycle --off-time 2 --box <BOX>",
    "lager usb usb1 recover --box <BOX> (re-power after an interrupted command)",
    "lager usb --box <BOX>          (list USB nets)",
]
