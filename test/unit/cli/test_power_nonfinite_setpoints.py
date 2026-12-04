# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Battery, e-load and solar setpoints refuse ``nan`` and ``inf``.

Each command range-checks its value with ``<``/``>`` comparisons, and every
comparison with NaN is false, so ``nan`` passed every range check and was sent
to the instrument. ``inf`` passed the checks that have no upper bound. These
tests stop at the box lookup, so nothing is sent anywhere.
"""
import importlib
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

# The package re-exports each command under its module's name, so import the
# modules themselves to patch them.
battery_mod = importlib.import_module("cli.commands.power.battery")
eload_mod = importlib.import_module("cli.commands.power.eload")
solar_mod = importlib.import_module("cli.commands.power.solar")


class _Reached(Exception):
    pass


def _stop(*_args, **_kwargs):
    raise _Reached()


@pytest.fixture(autouse=True)
def _no_box(monkeypatch):
    monkeypatch.setattr(battery_mod, "resolve_box_locked", _stop)
    monkeypatch.setattr(eload_mod, "resolve_box_locked", _stop)
    monkeypatch.setattr(solar_mod, "_run_backend", _stop)


def _invoke(command, args):
    return CliRunner().invoke(command, list(args),
                              obj=SimpleNamespace(netname="net1"))


BATTERY_CASES = [
    (name, bad)
    for name in ("soc", "voc", "batt-full", "batt-empty", "capacity",
                 "current-limit", "ovp", "ocp")
    for bad in ("nan", "inf")
]


@pytest.mark.parametrize("name,bad", BATTERY_CASES)
def test_battery_refuses_non_finite_value(name, bad):
    result = _invoke(battery_mod.battery.commands[name], [bad])
    assert not isinstance(result.exception, _Reached), result.output
    assert result.exit_code == 1
    assert "not a valid number" in result.output


@pytest.mark.parametrize("name", ["cc", "cv", "cr", "cp"])
@pytest.mark.parametrize("bad", ["nan", "inf"])
def test_eload_refuses_non_finite_value(name, bad):
    result = _invoke(eload_mod.eload.commands[name], [bad])
    assert not isinstance(result.exception, _Reached), result.output
    assert result.exit_code == 1


@pytest.mark.parametrize("name", ["irradiance", "resistance"])
def test_solar_refuses_nan(name):
    result = _invoke(solar_mod.solar.commands[name], ["nan"])
    assert not isinstance(result.exception, _Reached), result.output
    assert result.exit_code == 2


def test_finite_values_still_reach_the_box():
    assert isinstance(_invoke(battery_mod.battery.commands["soc"], ["80"]).exception, _Reached)
    assert isinstance(_invoke(eload_mod.eload.commands["cc"], ["0.5"]).exception, _Reached)
    assert isinstance(_invoke(solar_mod.solar.commands["irradiance"], ["1000"]).exception, _Reached)
