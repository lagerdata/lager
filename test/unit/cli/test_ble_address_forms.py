# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager ble` addresses: a Bluetooth address for a Linux Box, and the UUID a
Mac Box lists for a device, since macOS shows no Bluetooth address. The CLI
passes either on and the Box decides; anything else is refused before a
request, naming both forms. The scan table keeps its Linux layout for
Bluetooth addresses and widens its address column for UUIDs.
"""
from __future__ import annotations

import importlib

import click
import pytest

# The package exports the `ble` command under the module's name.
ble = importlib.import_module("cli.commands.communication.ble")

DEVICE = "6A754294-568C-8709-D27B-AF002F648EBF"


def _validate(address):
    ctx = click.Context(click.Command("ble"))
    ble._validate_ble_address(ctx, address)


@pytest.mark.parametrize("address", ["00:11:22:33:44:55", "aa-bb-cc-dd-ee-ff",
                                     DEVICE, DEVICE.lower()])
def test_both_forms_are_passed_on(address):
    _validate(address)


@pytest.mark.parametrize("address", ["", "nope", DEVICE + "0", DEVICE + "\n",
                                     DEVICE.replace("-", ""), "00:11:22:33:44",
                                     "00:11:22:33:44:55\n",
                                     "00:11:22:33:44:55:66", "00:11:22:33:44:556"])
def test_anything_else_is_refused_naming_both_forms(address, capsys):
    with pytest.raises(SystemExit) as exc:
        _validate(address)
    assert exc.value.code == 2  # exit_codes.USAGE
    err = capsys.readouterr().err
    assert "XX:XX:XX:XX:XX:XX" in err and "On a Mac Box" in err


def test_the_linux_table_is_as_it_was():
    devices = [{"name": "sensor", "address": "00:11:22:33:44:55", "rssi": -60}]
    assert ble._format_device_table(devices).splitlines() == [
        f"{'Name':<20} {'Address':<17} {'RSSI'}",
        "-" * 50,
        f"{'sensor':<20} {'00:11:22:33:44:55':<17} -60",
    ]


def test_a_mac_box_s_uuids_line_up():
    devices = [{"name": "sensor", "address": DEVICE, "rssi": -60},
               {"name": "tag", "address": DEVICE.replace("6A", "7B"), "rssi": -71}]
    for verbose in (False, True):
        lines = ble._format_device_table(devices, verbose=verbose).splitlines()
        rssi_at = {line.index(" -") for line in lines[2:]}
        assert len(rssi_at) == 1, lines
        assert lines[0].index("RSSI") == rssi_at.pop() + 1
