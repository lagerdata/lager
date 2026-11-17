# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
GPO (GPIO Output) command for setting digital output states.

This module provides the `lager gpo` command for setting GPIO output level
on LabJack devices.
"""
from __future__ import annotations

import json

import click
from ...output import json_flag_default

from ...context import get_default_net
from ...core.net_group import NetCommand
from ...core.net_helpers import (
    resolve_box,
    resolve_box_locked,
    list_nets_by_role,
    display_nets_table,
    post_net_command,
    split_value_from_net,
    validate_net_exists,
)


GPIO_ROLE = "gpio"
_LEVELS = ("low", "high", "on", "off", "0", "1", "toggle")


def _level_label(value: int) -> str:
    return "HIGH" if value == 1 else "LOW"


@click.command(name="gpo", cls=NetCommand, help="Set GPIO output level (0/1, low/high, off/on, toggle)")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
# The level persists without it (see the note printed below). Kept, hidden
# from --help, so scripts that pass --hold still run.
@click.option("--hold", is_flag=True, default=False, hidden=True,
              help="Has no effect: the output level persists after the command returns")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Emit a machine-readable JSON object instead of formatted text")
@click.argument("netname", required=False, metavar="[NET_NAME]")
@click.argument("level", required=False, metavar="[LEVEL]",
                type=click.Choice(_LEVELS, case_sensitive=False))
def gpo(ctx, box, netname, level, hold, as_json):
    """Set the output level of a GPIO output net.

    Level can be: low, high, on, off, 0, 1, or toggle.
    If no netname is provided, lists available GPIO nets.
    """
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'gpio')

    box_ip = resolve_box_locked(ctx, box, 'gpo')
    # `lager gpo high` with a default GPIO net: high is the level, not a net.
    netname, level = split_value_from_net(box_ip, netname, level,
                                          get_default_net(ctx, 'gpio'), GPIO_ROLE,
                                          lambda t: t.lower() in _LEVELS)
    if level is not None:
        level = level.lower()

    # If still no netname, list available GPIO nets
    if netname is None:
        nets = list_nets_by_role(ctx, box_ip, GPIO_ROLE)
        display_nets_table(nets, empty_message="No GPIO nets found on this box.")
        return

    # Validate net exists with GPIO role
    net = validate_net_exists(ctx, box_ip, netname, GPIO_ROLE)
    if net is None:
        return  # Error already displayed

    # If we have a net but no level, show error with detailed explanation
    if level is None:
        click.secho("Error: LEVEL argument required", fg='red', err=True)
        click.echo("\nUsage: lager gpo [NET_NAME] [LEVEL] --box [BOX_NAME]", err=True)
        click.echo("\nAvailable levels:", err=True)
        click.echo("  high, on, 1   - Set output HIGH (typically 3.3V or 5V)", err=True)
        click.echo("  low, off, 0   - Set output LOW (0V / ground)", err=True)
        click.echo("  toggle        - Invert current state (HIGH->LOW or LOW->HIGH)", err=True)
        click.echo(f"\nExample: lager gpo {netname} high --box {box or '[BOX_NAME]'}", err=True)
        ctx.exit(1)

    result = post_net_command(ctx, box_ip, netname, "output", role="gpio",
                              quiet=True, level=level)
    value = int(result.get("value"))
    level_str = _level_label(value)
    toggled = level.lower() == "toggle"

    if as_json:
        click.echo(json.dumps({
            "netname": netname,
            "value": value,
            "level": level_str,
            "toggled": toggled,
        }))
    elif toggled:
        click.secho(f"GPIO '{netname}' toggled to {level_str}", fg="green")
    else:
        click.secho(f"GPIO '{netname}' set to {level_str}", fg="green")

    if hold:
        # Over the stateless HTTP path there is no per-command process whose
        # exit could release the pin: hardware_service keeps the device session
        # open persistently (and FT232H pin state survives reopen via its
        # /tmp cache), so the driven level persists after this command returns
        # regardless of --hold. The old "hold until Ctrl+C, release on exit"
        # semantic no longer exists — see the matching note in the box handler
        # (box/lager/http_handlers/net_command.py, _gpio "output" action).
        # The flag is kept (as a no-op) so existing scripts don't break.
        click.echo(
            "Note: --hold is a no-op over the HTTP path. The output level "
            "persists after this command returns (hardware_service keeps the "
            "device session open); there is no hold-then-release-on-exit "
            "behavior anymore."
        )


gpo.net_examples = [
    "lager gpo gpo1 high --box <BOX>",
    "lager gpo gpo1 toggle --box <BOX>",
    "lager gpo gpo1 high --json --box <BOX>",
    "lager gpo --box <BOX>          (list GPIO nets)",
]
