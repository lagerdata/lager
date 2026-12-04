#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""FTDI ACBUS pins (AC0-AC7, bits 8-15) are refused for gpio nets at save time.

The box's FTDI GPIO driver uses pyftdi's GpioAsyncController, which is 8 bits
wide, so a gpio net on an ACBUS pin saved fine and then failed at its first
read or write. ``nets add``, ``nets add-batch``, ``nets add-all`` and the net
TUI now refuse or skip such a pin, also against a box whose scanner still
offers pins 8-15. Other roles and ADBUS pins are unchanged.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
sys.path.insert(0, REPO)

nets_mod = importlib.import_module('cli.commands.box.nets')
tui = importlib.import_module('cli.commands.box.net_tui')
from cli.commands.box.nets import nets as nets_group  # noqa: E402
from test.unit.cli.nets_http_fake import FakeBoxHTTP  # noqa: E402


FT232H_ADDR = "USB0::0x0403::0x6014::FT1ABCD::INSTR"
FT2232H_ADDR = "USB0::0x0403::0x6010::FT2ABCD::INSTR"

# Channel lists as a box from before this change advertises them: 4-15.
OLD_GPIO = [str(n) for n in range(4, 16)]

FT232H = {
    "name": "FTDI_FT232H", "vid": "0403", "pid": "6014", "serial": "FT1ABCD",
    "address": FT232H_ADDR,
    "net_type": ["spi", "i2c", "gpio", "debug", "uart"],
    "channels": {"spi": ["SPI0"], "i2c": ["I2C0"], "gpio": OLD_GPIO,
                 "debug": ["DEVICE_TYPE"], "uart": []},
}
# gpio only, so add-all has one role to pick and adds every offered pin.
FT2232H_GPIO_ONLY = {
    "name": "FTDI_FT2232H", "vid": "0403", "pid": "6010", "serial": "FT2ABCD",
    "address": FT2232H_ADDR,
    "net_type": ["gpio"],
    "channels": {"gpio": OLD_GPIO},
}


@pytest.fixture
def fake_box():
    box = FakeBoxHTTP([FT232H, FT2232H_GPIO_ONLY])
    with patch("requests.request", box.request), \
         patch("cli.box_storage.resolve_and_validate_box",
               lambda ctx, name: name or "testbox"), \
         patch.object(nets_mod, "_resolve_box", lambda ctx, name: name or "testbox"):
        yield box


def _invoke(args, **kw):
    return CliRunner().invoke(nets_group, args, **kw)


def _text(result) -> str:
    """stdout and stderr together, on every click version the CLI allows."""
    try:
        err = result.stderr
    except ValueError:      # click < 8.2 folds stderr into output already
        err = ""
    return result.output + err


class TestHelper:
    @pytest.mark.parametrize("pin", ["8", "15", "AC0", "ac7", 12])
    def test_acbus_gpio_on_ftdi_is_refused(self, pin):
        problem = nets_mod._ftdi_gpio_acbus_problem("gpio", "FTDI_FT232H", pin)
        assert problem and "ACBUS" in problem

    @pytest.mark.parametrize("pin", ["0", "4", "7", "AD4"])
    def test_adbus_gpio_is_fine(self, pin):
        assert nets_mod._ftdi_gpio_acbus_problem("gpio", "FTDI_FT2232H", pin) is None

    def test_other_roles_and_instruments_are_untouched(self):
        assert nets_mod._ftdi_gpio_acbus_problem("i2c", "FTDI_FT232H", "8") is None
        assert nets_mod._ftdi_gpio_acbus_problem("gpio", "LabJack_T7", "8") is None
        assert nets_mod._ftdi_gpio_acbus_problem("gpio", "Aardvark", "AC0") is None


class TestNetsAdd:
    @pytest.mark.parametrize("addr,pin", [(FT232H_ADDR, "8"), (FT232H_ADDR, "AC0"),
                                          (FT2232H_ADDR, "15")])
    def test_acbus_pin_is_refused_and_nothing_saved(self, fake_box, addr, pin):
        result = _invoke(["add", "acpin", "gpio", pin, addr, "--box", "b"])
        assert result.exit_code != 0
        assert "ACBUS" in _text(result)
        assert fake_box.saved_nets == []

    def test_adbus_pin_is_saved(self, fake_box):
        result = _invoke(["add", "adpin", "gpio", "4", FT232H_ADDR, "--box", "b"])
        assert result.exit_code == 0, _text(result)
        assert [n["name"] for n in fake_box.saved_nets] == ["adpin"]


class TestNetsAddBatch:
    def test_acbus_record_is_refused(self, fake_box, tmp_path):
        path = tmp_path / "nets.json"
        path.write_text(json.dumps([
            {"name": "ok", "role": "gpio", "channel": "5",
             "address": FT2232H_ADDR, "instrument": "FTDI_FT2232H"},
            {"name": "bad", "role": "gpio", "channel": "9",
             "address": FT2232H_ADDR, "instrument": "FTDI_FT2232H"},
        ]))
        result = _invoke(["add-batch", str(path), "--box", "b"])
        assert result.exit_code != 0
        assert "ACBUS" in _text(result)
        assert fake_box.saved_nets == []


class TestNetsAddAll:
    def test_acbus_pins_offered_by_an_old_box_are_skipped(self, fake_box):
        fake_box.instruments = [FT2232H_GPIO_ONLY]
        result = _invoke(["add-all", "--box", "b"], input="y\n")
        assert result.exit_code == 0, _text(result)
        assert sorted(str(n["pin"]) for n in fake_box.saved_nets) == ["4", "5", "6", "7"]


class TestTui:
    def test_acbus_rows_are_not_offered(self):
        app = tui.NetApp(ctx=None, dut="box", inst_list=[FT232H], nets=[])
        app._ensure_autogen_unsaved()
        gpio = [str(n.chan) for n in app.nets if n.type == "gpio" and not n.saved]
        assert gpio == ["4", "5", "6", "7"]
        # Other roles on the same part are still offered.
        assert any(n.type == "i2c" for n in app.nets)


class TestScannerTable:
    def test_every_scanned_ftdi_gpio_pin_is_one_nets_add_accepts(self):
        """The box's scanner stops offering 8-15 on the FT232H and FT2232H."""
        scanner = os.path.join(REPO, "box", "lager", "http_handlers", "usb_scanner.py")
        with open(scanner) as f:
            tree = ast.parse(f.read())
        maps = next(ast.literal_eval(node.value) for node in ast.walk(tree)
                    if isinstance(node, ast.AnnAssign)
                    and getattr(node.target, "id", None) == "CHANNEL_MAPS")
        for part in ("FTDI_FT232H", "FTDI_FT2232H", "FTDI_FT4232H"):
            for pin in maps[part]["gpio"]:
                assert nets_mod._ftdi_gpio_acbus_problem("gpio", part, pin) is None, (part, pin)
        assert maps["FTDI_FT232H"]["gpio"] == ["4", "5", "6", "7"]
        assert maps["FTDI_FT2232H"]["gpio"] == ["4", "5", "6", "7"]
