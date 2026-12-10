# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Keithley battery setters refuse NaN, infinity and non-numbers, and send
the number they parsed.

NaN compares false against every bound, so it used to slip past each
setter's range check and reach the instrument, whose -222 (out of range)
reply the set writes ignore. Each setter must refuse such a value with
BatteryBackendError before any instrument traffic.

The driver is spec-loaded with stubbed ``lager.*`` parents, following
test_battery_model_authoring.py.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types

import pytest

_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..")
)


def _stubs():
    exc = types.ModuleType("lager.exceptions")
    for cls in ("SupplyBackendError", "LibraryMissingError", "DeviceNotFoundError",
                "BatteryBackendError"):
        setattr(exc, cls, type(cls, (Exception,), {}))
    lager_pkg = types.ModuleType("lager")
    lager_pkg.exceptions = exc
    wrap = types.ModuleType("lager.instrument_wrappers.instrument_wrap")
    wrap.InstrumentWrapKeithley = object
    defines = types.ModuleType("lager.instrument_wrappers.keithley_defines")
    defines.Mode = types.SimpleNamespace(
        BatterySimulator=types.SimpleNamespace(to_cmd=lambda: "BATT"))
    defines.SimMethod = object
    util = types.ModuleType("lager.instrument_wrappers.util")
    util.InvalidEnumError = type("InvalidEnumError", (Exception,), {})
    return {
        "lager": lager_pkg,
        "lager.exceptions": exc,
        "lager.instrument_wrappers": types.ModuleType("lager.instrument_wrappers"),
        "lager.instrument_wrappers.instrument_wrap": wrap,
        "lager.instrument_wrappers.keithley_defines": defines,
        "lager.instrument_wrappers.util": util,
    }


def _load(name, relpath):
    path = os.path.join(_REPO_ROOT, *relpath.split("/"))
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def keithley_mod():
    for stub_name, stub in _stubs().items():
        sys.modules.setdefault(stub_name, stub)
    pkg_name = "kbsf_pkg"
    package = types.ModuleType(pkg_name)
    package.__path__ = [os.path.join(_REPO_ROOT, "box/lager/power/battery")]
    sys.modules[pkg_name] = package
    _load(pkg_name + ".battery_net", "box/lager/power/battery/battery_net.py")
    return _load(pkg_name + ".keithley", "box/lager/power/battery/keithley.py")


def _driver(keithley_mod):
    drv = object.__new__(keithley_mod.KeithleyBattery)
    drv.writes = []

    def write(cmd, check_errors=True):
        drv.writes.append(cmd)

    drv._write = write
    drv._query = lambda cmd: "0"
    drv._drain_error_queue = lambda ignore_codes=(): None
    drv._is_batt_output_on = lambda: False
    drv._ensure_batt_mode = lambda: None
    return drv


SETTERS = ("set_voc", "set_volt_full", "set_volt_empty", "set_capacity",
           "set_current_limit", "set_esr", "set_ovp", "set_ocp", "set_soc")


@pytest.mark.parametrize("setter", SETTERS)
@pytest.mark.parametrize("value", [float("nan"), "nan", float("inf"),
                                   float("-inf"), "1e400", "abc"])
def test_setter_refuses_non_finite_value(keithley_mod, setter, value):
    drv = _driver(keithley_mod)
    with pytest.raises(keithley_mod.BatteryBackendError):
        getattr(drv, setter)(value)
    assert drv.writes == []


@pytest.mark.parametrize("setter,value", [
    ("set_voc", 3.7), ("set_volt_full", 4.2), ("set_volt_empty", 3.0),
    ("set_capacity", 2.0), ("set_current_limit", 1.0), ("set_esr", 0.1),
    ("set_ovp", 4.5), ("set_ocp", 2.0), ("set_soc", 80),
])
def test_setter_still_writes_a_valid_value(keithley_mod, monkeypatch, setter, value):
    monkeypatch.setattr(keithley_mod.time, "sleep", lambda s: None)
    drv = _driver(keithley_mod)
    getattr(drv, setter)(value)
    assert drv.writes


@pytest.mark.parametrize("setter,value,command", [
    ("set_voc", " 3.7", ":BATT:SIM:VOC 3.7"),
    ("set_volt_full", "4.20e0", ":BATT:SIM:VOC:FULL 4.2"),
    ("set_volt_empty", 3, ":BATT:SIM:VOC:EMPT 3.0"),
    ("set_capacity", "2", ":BATT:SIM:CAP:LIM 2.0"),
    ("set_current_limit", "1.0\n", ":BATT:SIM:CURR:LIM 1.0"),
    ("set_ovp", "4.5 ", ":BATT:SIM:TVOL:PROT 4.5"),
    ("set_ocp", "2e0", ":BATT:SIM:CURR:PROT 2.0"),
])
def test_setter_writes_the_parsed_number(keithley_mod, monkeypatch, setter, value, command):
    """The command carries the number the checks accepted, never the raw
    input: a string such as "4.20e0" or one with a trailing newline is sent
    as the float it parsed to."""
    monkeypatch.setattr(keithley_mod.time, "sleep", lambda s: None)
    drv = _driver(keithley_mod)
    getattr(drv, setter)(value)
    assert command in drv.writes, drv.writes
