# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
GPI (GPIO Input) command for reading digital input states.

This module provides the `lager gpi` command for reading GPIO input state
(0 or 1) from LabJack devices.
"""
from __future__ import annotations

import json

import click
from ...output import json_flag_default

from ...context import get_default_net
from ...core.net_group import NetCommand
from ...core.param_types import FiniteFloatRange
from ...core.net_helpers import (
    resolve_box,
    resolve_box_locked,
    list_nets_by_role,
    display_nets_table,
    post_net_command,
    reading_float,
    validate_net_exists,
)


GPIO_ROLE = "gpio"


def _level_label(value: int) -> str:
    return "HIGH" if value == 1 else "LOW"


@click.command(name="gpi", cls=NetCommand, help="Read GPIO input state (0 or 1)")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option(
    "--wait-for",
    "wait_for",
    type=click.Choice(["high", "low", "1", "0"], case_sensitive=False),
    default=None,
    help="Block until pin reaches this level",
)
@click.option("--timeout", type=FiniteFloatRange(min=0), default=None,
              help="Timeout in seconds for --wait-for")
@click.option("--scan-rate", type=click.IntRange(min=1), default=None, help="LabJack streaming sample rate in Hz (advanced)")
@click.option("--scans-per-read", type=click.IntRange(min=1), default=None, help="LabJack scans per read batch (advanced)")
@click.option("--poll-interval", type=FiniteFloatRange(min=0), default=None, help="Poll interval in seconds for non-streaming drivers (advanced)")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Emit a machine-readable JSON object instead of formatted text")
@click.argument("netname", required=False, metavar="[NET_NAME]")
def gpi(ctx, box, wait_for, timeout, scan_rate, scans_per_read, poll_interval,
        netname, as_json):
    """Read the state of a GPIO input net.

    Returns 0 (low) or 1 (high).
    If no netname is provided, lists available GPIO nets.

    Use --wait-for to block until the pin reaches a target level.
    """
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'gpio')

    box_ip = resolve_box_locked(ctx, box, 'gpi')

    # If still no netname, list available GPIO nets
    if netname is None:
        nets = list_nets_by_role(ctx, box_ip, GPIO_ROLE)
        display_nets_table(nets, empty_message="No GPIO nets found on this box.")
        return

    # Validate net exists with GPIO role
    net = validate_net_exists(ctx, box_ip, netname, GPIO_ROLE)
    if net is None:
        return  # Error already displayed

    if wait_for is not None:
        wait_params = {"level": wait_for}
        if timeout is not None:
            wait_params["timeout"] = timeout
        if scan_rate is not None:
            wait_params["scan_rate"] = scan_rate
        if scans_per_read is not None:
            wait_params["scans_per_read"] = scans_per_read
        if poll_interval is not None:
            wait_params["poll_interval"] = poll_interval
        # The box holds the request until the level is reached (or the device
        # wait times out), so the HTTP client budget must exceed --timeout; with
        # no --timeout the wait is unbounded, matching the old :5000 behavior.
        http_timeout = (timeout + 20.0) if timeout is not None else None
        result = post_net_command(
            ctx, box_ip, netname, "wait_for_level", role="gpio",
            quiet=True, http_timeout=http_timeout, **wait_params)
        elapsed = reading_float(result.get("value"), netname, "elapsed time")
        if as_json:
            click.echo(json.dumps({
                "netname": netname, "level": wait_for, "elapsed_s": elapsed,
            }))
        else:
            click.secho(
                f"GPIO '{netname}' reached level {wait_for} in {elapsed:.4f}s",
                fg="green",
            )
    else:
        result = post_net_command(ctx, box_ip, netname, "input", role="gpio",
                                  quiet=True)
        value = int(reading_float(result.get("value"), netname, "level"))
        if as_json:
            click.echo(json.dumps({
                "netname": netname, "value": value, "level": _level_label(value),
            }))
        else:
            click.secho(
                f"GPIO '{netname}': {_level_label(value)} ({value})",
                fg="green",
            )


gpi.net_examples = [
    "lager gpi gpi1 --box <BOX>",
    "lager gpi gpi1 --wait-for high --timeout 5 --box <BOX>",
    "lager gpi gpi1 --json --box <BOX>",
    "lager gpi --box <BOX>          (list GPIO nets)",
]
