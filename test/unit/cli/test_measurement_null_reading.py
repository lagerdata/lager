# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""A reading the box could not put in JSON ends with an error, not a traceback.

The box's /net/command handler replaces every NaN or infinity in a reply with
null (``_json_safe``) after the action has built it. So an instrument that
returns a non-finite reading reaches the CLI as a successful reply with
``"value": null`` (or, for ``lager watt ... all``, with a null field).
``lager adc``, ``lager thermocouple``, ``lager dac``, ``lager watt`` and the
``lager eload`` mode commands passed that straight to ``float()``, which
raised ``TypeError``.

The box is mocked at the ``post_net_command`` boundary.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

adc_mod = importlib.import_module("cli.commands.measurement.adc")
dac_mod = importlib.import_module("cli.commands.measurement.dac")
tc_mod = importlib.import_module("cli.commands.measurement.thermocouple")
watt_mod = importlib.import_module("cli.commands.measurement.watt")
eload_mod = importlib.import_module("cli.commands.power.eload")


class _Obj:
    """Settable stand-in for the LagerContext."""


def _invoke(mod, command, args, reply):
    def fake_post(*_a, **_k):
        return reply

    with patch.object(mod, "post_net_command", fake_post), \
         patch.object(mod, "resolve_box", lambda *a, **k: "1.2.3.4"), \
         patch.object(mod, "resolve_box_locked", lambda *a, **k: "1.2.3.4"), \
         patch.object(mod, "validate_net_exists",
                      lambda ctx, ip, name, role: {"name": name}), \
         patch.object(mod, "get_default_net", lambda ctx, t: None):
        return CliRunner().invoke(command, args, obj=_Obj())


# The box's reply when the reading was NaN or infinite.
_NO_VALUE = {"success": True, "action": "read", "message": "nan V", "value": None}

CASES = [
    pytest.param(adc_mod, adc_mod.adc, ["adc1"], _NO_VALUE, "voltage", id="adc"),
    pytest.param(adc_mod, adc_mod.adc, ["adc1", "--json"], _NO_VALUE, "voltage",
                 id="adc-json"),
    pytest.param(tc_mod, tc_mod.thermocouple, ["tc1"], _NO_VALUE, "temperature",
                 id="thermocouple"),
    pytest.param(dac_mod, dac_mod.dac, ["dac1"], _NO_VALUE, "voltage", id="dac-read"),
    pytest.param(dac_mod, dac_mod.dac, ["dac1", "1.5"], _NO_VALUE, "voltage",
                 id="dac-set"),
    pytest.param(watt_mod, watt_mod.watt, ["watt1", "current"], _NO_VALUE,
                 "current", id="watt-current"),
    pytest.param(watt_mod, watt_mod.watt, ["watt1", "all"],
                 {"success": True, "message": "",
                  "value": {"current": None, "voltage": 3.3, "power": None,
                            "duration_s": 0.1}},
                 "current", id="watt-all-null-field"),
    pytest.param(watt_mod, watt_mod.watt, ["watt1", "all"], _NO_VALUE,
                 "current", id="watt-all-null-value"),
]


@pytest.mark.parametrize("mod,command,args,reply,quantity", CASES)
def test_missing_reading_is_an_error_not_a_traceback(mod, command, args, reply,
                                                     quantity):
    result = _invoke(mod, command, args, reply)
    # A TypeError from float(None), or an AttributeError from None.get() in
    # `watt ... all`, would surface here as the exception.
    assert not isinstance(result.exception, (TypeError, AttributeError)), \
        result.exception
    assert result.exit_code == 1, result.output
    assert f"no {quantity} reading for net" in result.output


@pytest.mark.parametrize("mode,args,quantity", [
    ("cc", [], "current setpoint"),
    ("cv", ["3.3"], "voltage setpoint"),
])
def test_eload_missing_setpoint_is_an_error_not_a_traceback(mode, args, quantity):
    import click

    @click.command()
    @click.argument("value", required=False, type=float)
    @click.pass_context
    def cmd(ctx, value):
        eload_mod._run_eload(ctx, "1.2.3.4", "eload1", mode, value)

    with patch.object(eload_mod, "post_net_command", lambda *a, **k: _NO_VALUE):
        result = CliRunner().invoke(cmd, args, obj=_Obj())
    assert not isinstance(result.exception, TypeError), result.exception
    assert result.exit_code == 1, result.output
    assert f"no {quantity} reading for net 'eload1'" in result.output


def test_watt_all_json_error_envelope_on_null_field():
    reply = {"success": True, "message": "",
             "value": {"current": 0.1, "voltage": None, "power": 0.3,
                       "duration_s": 0.1}}
    result = _invoke(watt_mod, watt_mod.watt, ["watt1", "all", "--json"],
                     reply)
    assert result.exit_code == 1
    # Nothing was printed as if it were a measurement.
    assert '"current"' not in result.stdout


@pytest.mark.parametrize("mod,command,args,key", [
    pytest.param(adc_mod, adc_mod.adc, ["adc1", "--json"], "voltage", id="adc"),
    pytest.param(tc_mod, tc_mod.thermocouple, ["tc1", "--json"],
                 "temperature_c", id="thermocouple"),
    pytest.param(dac_mod, dac_mod.dac, ["dac1", "--json"], "voltage",
                 id="dac"),
])
def test_finite_reading_still_prints(mod, command, args, key):
    result = _invoke(mod, command, args,
                     {"success": True, "message": "", "value": 1.25})
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[key] == 1.25
