# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Getters that print a reading also return it.

A supply driver's ``voltage()`` / ``current()`` / ``ocp()`` / ``ovp()`` with no
value, and the module-level getters in ``lager.power.supply``,
``lager.power.battery`` and ``lager.power.solar``, used to print the reading
and return ``None``. They still print exactly what they printed, and now also
return the number, so a script can use it.

Each driver is built with ``__new__`` (no instrument) and its instrument
queries are replaced with canned answers in the shapes the real instruments
give: plain numbers, numbers with a unit, and ``"n/a"``.
"""

from __future__ import annotations

import time

import pytest

reading_mod = pytest.importorskip("lager.util.reading")
from lager.util.reading import reading  # noqa: E402


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _s: None)


@pytest.mark.parametrize("raw,expected", [
    (3.3, 3.3), (2, 2.0), ("3.300", 3.3), ("3.3 V", 3.3), ("+1.25E-02", 0.0125),
    ("-0.5A", -0.5), ("n/a", None), ("", None), (None, None), (True, None),
])
def test_reading(raw, expected):
    assert reading(raw) == expected


def _driver(dotted, **attrs):
    mod_name, _, cls_name = dotted.rpartition(".")
    cls = getattr(__import__(mod_name, fromlist=[cls_name]), cls_name)
    drv = cls.__new__(cls)
    for k, v in attrs.items():
        setattr(drv, k, v)
    return drv


def _rigol_dp800():
    return _driver(
        "lager.power.supply.rigol_dp800.RigolDP800", channel=1,
        measure_voltage=lambda ch: "3.2999",
        get_channel_current=lambda source=None: "0.5",
        get_overcurrent_protection_value=lambda ch=None: "1.2",
        get_overvoltage_protection_value=lambda ch=None: "5.5")


def _rigol_dp700():
    return _driver(
        "lager.power.supply.rigol_dp700.RigolDP700",
        get_channel_voltage=lambda source=None, channel=None: 3.2999,
        get_channel_current=lambda source=None, channel=None: 0.5,
        get_overcurrent_protection_value=lambda: 1.2,
        get_overvoltage_protection_value=lambda: 5.5)


def _keithley():
    return _driver(
        "lager.power.supply.keithley.Keithley2281S",
        output_is_enabled=lambda *a: True,
        _meas_v=lambda: "+1.500000E-01A,+3.299900E+00V,+3.369820E+05s",
        _meas_i=lambda: "0.5",
        _safe_query_no_mode=lambda cmd, default=None: "1.2" if "CURR" in cmd else "5.5")


def _keysight():
    return _driver(
        "lager.power.supply.keysight_e36000.KeysightE36000", chan=1,
        output_is_enabled=lambda ch=None: True,
        measure_voltage=lambda ch=None: 3.2999,
        measure_current=lambda ch=None: 0.5,
        get_overcurrent_protection=lambda ch=None: 1.2,
        get_overvoltage_protection=lambda ch=None: 5.5)


def _ea():
    return _driver(
        "lager.power.supply.ea.EA",
        _apply_safe_settings_sequence=lambda **kw: None,
        _enabled=lambda: True,
        _meas_v=lambda: "3.2999 V",
        _meas_i=lambda: "0.5 A",
        _get_ocp=lambda: "1.2 A",
        _get_ovp=lambda: "5.5 V")


SUPPLIES = {
    "rigol_dp800": (_rigol_dp800, {"voltage": 3.2999, "current": 0.5, "ocp": 1.2, "ovp": 5.5}),
    "rigol_dp700": (_rigol_dp700, {"voltage": 3.2999, "current": 0.5, "ocp": 1.2, "ovp": 5.5}),
    "keithley": (_keithley, {"voltage": 3.2999, "current": 0.5, "ocp": 1.2, "ovp": 5.5}),
    "keysight_e36000": (_keysight, {"voltage": 3.2999, "current": 0.5, "ocp": 1.2, "ovp": 5.5}),
    "ea": (_ea, {"voltage": 3.2999, "current": 0.5, "ocp": 1.2, "ovp": 5.5}),
}
CASES = [(name, method, value) for name, (_b, reads) in SUPPLIES.items()
         for method, value in reads.items()]


@pytest.mark.parametrize("name,method,expected", CASES,
                         ids=[f"{n}.{m}" for n, m, _v in CASES])
def test_supply_driver_read_prints_and_returns(capsys, name, method, expected):
    drv = SUPPLIES[name][0]()
    result = getattr(drv, method)()
    out = capsys.readouterr().out
    assert result == pytest.approx(expected)
    assert out.strip(), f"{name}.{method}() no longer prints its reading"


def test_siglent_reads_return(capsys):
    drv = _driver(
        "lager.power.supply.siglent_spd1000.SiglentSPD1000X",
        get_channel_voltage=lambda source=None, channel=None: 3.3,
        get_channel_current=lambda source=None, channel=None: 0.25,
        _reject_protection=lambda ocp, ovp: None)
    assert drv.voltage() == pytest.approx(3.3)
    assert drv.current() == pytest.approx(0.25)
    assert "Voltage: 3.3000" in capsys.readouterr().out


def test_setter_still_returns_none(capsys):
    drv = _rigol_dp700()
    drv.set_channel_voltage = lambda value, source=None: None
    drv.set_overcurrent_protection_value = lambda value, source=None: None
    assert drv.voltage(3.3) is None
    assert "Voltage set to" in capsys.readouterr().out


def test_unparsable_read_returns_none(capsys):
    drv = _driver("lager.power.supply.keithley.Keithley2281S",
                  _safe_query_no_mode=lambda cmd, default=None: "n/a")
    assert drv.ocp() is None
    assert "OCP Limit: n/a" in capsys.readouterr().out


# ---------------- module-level getters pass the value through ----------------

def test_supply_module_getters_return(monkeypatch, capsys):
    dispatcher = pytest.importorskip("lager.power.supply.dispatcher")
    drv = _rigol_dp800()
    drv.state = lambda: {"channel": 1, "enabled": True}
    monkeypatch.setattr(dispatcher._dispatcher, "_resolve_net_and_driver",
                        lambda name: (drv, 1))
    monkeypatch.setattr(dispatcher.safety, "check", lambda *a, **k: None)
    assert dispatcher.voltage("VDD") == pytest.approx(3.2999)
    assert dispatcher.current("VDD") == pytest.approx(0.5)
    assert dispatcher.ocp("VDD") == pytest.approx(1.2)
    assert dispatcher.ovp("VDD") == pytest.approx(5.5)
    assert dispatcher.state("VDD") == {"channel": 1, "enabled": True}
    assert "Voltage:" in capsys.readouterr().out


def test_battery_module_getters_return(monkeypatch):
    dispatcher = pytest.importorskip("lager.power.battery.dispatcher")

    class FakeBattery:
        def soc(self, value=None):
            return None if value is not None else 80.0

        def voc(self, value=None):
            return None if value is not None else 4.1

        def print_state(self):
            return {"soc": 80.0}

    monkeypatch.setattr(dispatcher._dispatcher, "_resolve_net_and_driver",
                        lambda name: (FakeBattery(), 1))
    monkeypatch.setattr(dispatcher.safety, "check", lambda *a, **k: None)
    assert dispatcher.set_soc("BATT") == 80.0
    assert dispatcher.set_voc("BATT") == 4.1
    assert dispatcher.set_soc("BATT", value=50) is None
    assert dispatcher.print_state("BATT") == {"soc": 80.0}


def test_solar_module_getters_return(monkeypatch, capsys):
    dispatcher = pytest.importorskip("lager.power.solar.dispatcher")

    class FakeSolar:
        def connect_instrument(self):
            pass

        def irradiance(self, value=None):
            return "1000"

        def voc(self):
            return "21.5 V"

        def resistance(self, value=None):
            return "n/a"

    monkeypatch.setattr(dispatcher._dispatcher, "resolve_driver", lambda name: FakeSolar())
    assert dispatcher.irradiance("PV") == 1000.0
    assert dispatcher.voc("PV") == 21.5
    assert dispatcher.resistance("PV") is None
    out = capsys.readouterr().out
    assert "21.5 V" in out and "n/a" in out
