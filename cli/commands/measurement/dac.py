# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
DAC (Digital-to-Analog Converter) command for setting analog voltages.

This module provides the `lager dac` command for setting or reading voltage
on DAC nets connected to LabJack devices.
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
    reading_float,
    split_value_from_net,
    validate_net_exists,
)


DAC_ROLE = "dac"


def _is_number(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True


#: No supported DAC goes past 5 V: the LabJack T7 and the MCC USB-202 take
#: 0-5 V and the LabJack U3 0.04-4.95 V. The box refuses a value inside this
#: range that the net's own instrument cannot output.
DAC_MIN_VOLTAGE, DAC_MAX_VOLTAGE = 0.0, 5.0


def _parse_voltage(voltage: str) -> float:
    """VOLTAGE as a float, or exit 2 (usage) with the error envelope."""
    from ...errors import die
    from ... import exit_codes
    usage = "lager dac [NET_NAME] [VOLTAGE] --box <BOX>"
    if voltage.startswith("--"):
        die(f"No such option: {voltage}", fixes=["lager dac --help"],
            exit_code=exit_codes.USAGE)
    try:
        value = float(voltage)
    except ValueError:
        die(f"'{voltage}' is not a valid voltage value",
            cause="VOLTAGE must be a number, e.g. 3.3.", fixes=[usage],
            exit_code=exit_codes.USAGE)
    if not DAC_MIN_VOLTAGE <= value <= DAC_MAX_VOLTAGE:
        # A read of an output at 0 V can come back a few microvolts below
        # zero, so a set back to that reading lands here.
        near_zero = -0.01 <= value < 0
        die(f"Voltage must be between {DAC_MIN_VOLTAGE} and {DAC_MAX_VOLTAGE} V, "
            f"got {value:g} V",
            cause=("A read at 0 V can show a few microvolts below zero; "
                   "set 0 instead." if near_zero else None),
            fixes=["lager dac [NET_NAME] 0 --box <BOX>"] if near_zero else None,
            exit_code=exit_codes.USAGE)
    return value


# ignore_unknown_options: `lager dac dac1 -0.5` passes -0.5 as the voltage,
# for the range check to refuse, instead of failing as an unknown option.
@click.command(name="dac", cls=NetCommand, help="Set or read DAC output voltage",
               context_settings={"ignore_unknown_options": True})
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Emit a machine-readable JSON object instead of formatted text")
@click.argument("netname", required=False, metavar="[NET_NAME]")
@click.argument("voltage", required=False)
def dac(ctx, box, netname, voltage, as_json):
    """Set or read voltage from a DAC (digital-to-analog converter) net.

    If no voltage is provided, reads the current DAC value.
    If no netname is provided, lists available DAC nets.
    """
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'dac')

    # A bad value is a usage error even when the box is down: check it before
    # the box is contacted when both arguments are given.
    if voltage is not None:
        _parse_voltage(voltage)

    box_ip = resolve_box_locked(ctx, box, 'dac')
    # `lager dac 3.3` with a default DAC net: 3.3 is the voltage, not a net.
    netname, voltage = split_value_from_net(box_ip, netname, voltage,
                                            get_default_net(ctx, 'dac'), DAC_ROLE,
                                            _is_number)

    # If still no netname, list available DAC nets
    if netname is None:
        nets = list_nets_by_role(ctx, box_ip, DAC_ROLE)
        display_nets_table(nets, empty_message="No DAC nets found on this box.")
        return

    # Validate net exists before executing
    if validate_net_exists(ctx, box_ip, netname, DAC_ROLE) is None:
        return

    if voltage is not None:
        voltage_float = _parse_voltage(voltage)
        result = post_net_command(ctx, box_ip, netname, "set", role="dac",
                                  quiet=True, value=voltage_float)
        value = reading_float(result.get("value"), netname, "voltage")
        if as_json:
            click.echo(json.dumps({
                "netname": netname, "action": "set", "voltage": value,
            }))
        else:
            click.secho(f"DAC '{netname}' set to {value:.6f} V", fg="green")
    else:
        result = post_net_command(ctx, box_ip, netname, "read", role="dac", quiet=True)
        value = reading_float(result.get("value"), netname, "voltage")
        if as_json:
            click.echo(json.dumps({
                "netname": netname, "action": "read", "voltage": value,
            }))
        else:
            click.secho(f"DAC '{netname}': {value:.6f} V", fg="green")


dac.net_examples = [
    "lager dac dac1 3.3 --box <BOX>      (set 3.3 V)",
    "lager dac dac1 --box <BOX>          (read current value)",
    "lager dac dac1 --json --box <BOX>   (JSON read)",
    "lager dac --box <BOX>               (list DAC nets)",
]
