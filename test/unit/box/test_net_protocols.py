# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Every family of a net type provides its protocol in ``lager.nets.api``.

The protocols are what the stubs, the Python reference, the skill's
``python-api.md`` and the MCP reference tell a script it can call. A protocol
method one instrument family lacks is a script that type-checks and then fails
on that bench, so for every family ``Net.get`` can return, each protocol
member must resolve (Net, then mapper, then driver: the runtime order) and
accept the protocol's arguments.

It also pins the other direction: ``Net.get`` hands out the classes listed
here, so a new instrument branch in ``Net.get`` has to be added to this table
(and so checked against its protocol).
"""

from __future__ import annotations

import inspect
import typing

import pytest

from test.framework.api_surface import (
    bind_like, import_dotted, net_chain, resolve, unwrap,
)

netmod = pytest.importorskip("lager.nets.net")
api = pytest.importorskip("lager.nets.api")
from lager.nets.constants import NetType  # noqa: E402

#: Net types whose Net.get result is a ``Net`` forwarding to a mapper, as
#: (NetType, protocol, saved-net role, instrument string, driver class or None).
MAPPED = [
    (NetType.PowerSupply, "PowerSupplyNet", "power-supply", "Keithley_2281S",
     "lager.power.supply.keithley.Keithley2281S"),
    (NetType.PowerSupply, "PowerSupplyNet", "power-supply", "Rigol_DP821",
     "lager.power.supply.rigol_dp800.RigolDP800"),
    (NetType.PowerSupply, "PowerSupplyNet", "power-supply", "Rigol_DP711",
     "lager.power.supply.rigol_dp700.RigolDP700"),
    (NetType.PowerSupply, "PowerSupplyNet", "power-supply", "Siglent_SPD1168X",
     "lager.power.supply.siglent_spd1000.SiglentSPD1000X"),
    (NetType.PowerSupply, "PowerSupplyNet", "power-supply", "EA_PSB_10060-60",
     "lager.power.supply.ea.EA"),
    (NetType.PowerSupply, "PowerSupplyNet", "power-supply", "Keysight_E36312A",
     "lager.power.supply.keysight_e36000.KeysightE36000"),
    (NetType.Battery, "BatteryNet", "battery", "Keithley_2281S",
     "lager.power.battery.keithley.KeithleyBattery"),
    (NetType.ELoad, "ELoadNet", "eload", "Rigol_DL3021",
     "lager.power.eload.rigol_dl3021.RigolDL3021"),
    (NetType.ELoad, "ELoadNet", "eload", "GWInstek_PEL-3021",
     "lager.power.eload.gwinstek_pel3000.GWInstekPEL3000"),
    (NetType.Analog, "AnalogNet", "analog", "Rigol_MSO5204", None),
    (NetType.Analog, "AnalogNet", "analog", "PicoScope_2204A", None),
    (NetType.Logic, "LogicNet", "logic", "Rigol_MSO5204", None),
]

#: Net types whose Net.get result is a plain object: (NetType, protocol, classes).
PLAIN = [
    (NetType.GPIO, "GPIONet", [
        "lager.io.gpio.labjack_t7.LabJackGPIO", "lager.io.gpio.labjack_ud.LabJackUDGPIO",
        "lager.io.gpio.usb202.USB202GPIO", "lager.io.gpio.ft232h_gpio.FT232HGPIO",
        "lager.io.gpio.aardvark_gpio.AardvarkGPIO", "lager.io.gpio.ykush3_gpio.YKUSH3GPIO"]),
    (NetType.ADC, "ADCNet", [
        "lager.io.adc.labjack_t7.LabJackADC", "lager.io.adc.labjack_ud.LabJackUDADC",
        "lager.io.adc.usb202.USB202ADC"]),
    (NetType.DAC, "DACNet", [
        "lager.io.dac.labjack_t7.LabJackDAC", "lager.io.dac.labjack_ud.LabJackUDDAC",
        "lager.io.dac.usb202.USB202DAC"]),
    (NetType.Debug, "DebugNet", ["lager.nets.debug_net.DebugNet"]),
    (NetType.UART, "UARTNet", ["lager.protocols.uart.uart_net.UARTNet"]),
    (NetType.SPI, "SPINet", ["lager.protocols.spi.spi_net.SPINet"]),
    (NetType.I2C, "I2CNet", ["lager.protocols.i2c.i2c_net.I2CNet"]),
    (NetType.Usb, "UsbNet", ["lager.automation.usb_hub.usb_net_wrapper.USBNetWrapper"]),
    (NetType.Solar, "SolarNet", ["lager.power.solar.solar_net_wrapper.SolarNetWrapper"]),
    (NetType.Audio, "AudioNet", ["lager.automation.audio.audio_net_wrapper.AudioNetWrapper"]),
    (NetType.Webcam, "WebcamNet", ["lager.automation.webcam.webcam_net_wrapper.WebcamNetWrapper"]),
    (NetType.Thermocouple, "ThermocoupleNet",
     ["lager.measurement.thermocouple.phidget.PhidgetThermocouple"]),
    (NetType.WattMeter, "WattMeterNet", [
        "lager.measurement.watt.yocto_watt.YoctoWatt",
        "lager.measurement.watt.joulescope_js220.JoulescopeJS220",
        "lager.measurement.watt.ppk2_watt.PPK2Watt"]),
    (NetType.EnergyAnalyzer, "EnergyAnalyzerNet", [
        "lager.measurement.energy_analyzer.joulescope_energy.JoulescopeEnergyAnalyzer",
        "lager.measurement.energy_analyzer.ppk2_energy.PPK2EnergyAnalyzer"]),
    (NetType.DMM, "DMMNet", ["lager.measurement.dmm.dmm_net.DMMNet"]),
    (NetType.BleSniffer, "BleSnifferNet", ["lager.protocols.ble_sniffer.ble_sniffer_net.BleSnifferNet"]),
    (NetType.Hsm, "HsmNet", ["lager.security.hsm.yubihsm2.YubiHsm2"]),
    (NetType.Id, "IdNet", ["lager.nets.id_net.IdNet"]),
    (NetType.Rotation, "RotationNet", ["lager.rotation.Rotation"]),
    (NetType.Wifi, "WifiNet", ["lager.protocols.wifi.Wifi"]),
    (NetType.Router, "RouterNet", ["lager.protocols.mikrotik.router.MikroTikRouter"]),
    (NetType.Actuate, "ActuateNet", ["lager.actuate.Actuate"]),
    (NetType.Arm, "ArmNet", ["lager.automation.arm.rotrics.Dexarm"]),
]

#: Net types Net.get builds no object of its own for.
UNTYPED = {NetType.Waveform, NetType.PowerSupply2Q}


def _members(protocol):
    """``{name: kind}`` of a protocol's own members: method, property or attribute."""
    out = {}
    for name, value in vars(protocol).items():
        if name.startswith("_"):
            continue
        if isinstance(value, property):
            out[name] = "property"
        elif inspect.isfunction(value):
            out[name] = "method"
    for name in getattr(protocol, "__annotations__", {}):
        out.setdefault(name, "attribute")
    return out


def _sets_attribute(classes, name):
    """Whether some class in ``classes`` (or a base) assigns ``self.<name>``."""
    for cls in classes:
        for klass in cls.__mro__:
            if klass is object:
                continue
            try:
                source = inspect.getsource(klass)
            except (OSError, TypeError):
                continue
            if f"self.{name} =" in source or f"self.{name}:" in source:
                return True
    return False


def _check(protocol, chain, instances=()):
    problems = []
    for name, kind in _members(protocol).items():
        where, found = resolve(chain, name)
        if kind == "method":
            if found is None:
                problems.append(f"{name}(): not found on "
                                + ", ".join(c.__name__ for _w, c in chain if c))
                continue
            func = unwrap(found)
            if not callable(func):
                problems.append(f"{name}(): {where} has a non-callable {name}")
                continue
            ref = inspect.signature(vars(protocol)[name])
            bad = bind_like(func, ref)
            if bad:
                problems.append(f"{name}() ({where}): {bad}")
        else:
            if found is not None:
                continue
            if any(name in vars(obj) for obj in instances if hasattr(obj, "__dict__")):
                continue
            if _sets_attribute([c for _w, c in chain if c], name):
                continue
            problems.append(f"{name}: no attribute or property of that name")
    return problems


@pytest.fixture
def make_net(monkeypatch):
    def build(net_type, role, instrument):
        saved = [{
            "name": "N1", "role": role, "instrument": instrument,
            "address": "USB0::0x0000::0x0000::TEST::INSTR", "pin": 1,
        }]
        monkeypatch.setattr(netmod.Net, "get_local_nets", classmethod(lambda cls: saved))
        net = netmod.Net._get_unguarded("N1", net_type)
        assert net is not None, f"Net.get built nothing for {instrument}"
        return net
    return build


@pytest.mark.parametrize("net_type,proto,role,instrument,driver", MAPPED,
                         ids=[f"{p}-{i}" for _t, p, _r, i, _d in MAPPED])
def test_mapped_families_provide_their_protocol(make_net, net_type, proto, role,
                                                instrument, driver):
    net = make_net(net_type, role, instrument)
    driver_cls = import_dotted(driver) if driver else None
    problems = _check(getattr(api, proto), net_chain(net, driver_cls),
                      instances=(net, net.device))
    assert not problems, f"{instrument} vs {proto}:\n  " + "\n  ".join(problems)


@pytest.mark.parametrize("net_type,proto,classes", PLAIN,
                         ids=[p for _t, p, _c in PLAIN])
def test_plain_families_provide_their_protocol(net_type, proto, classes):
    failures = []
    for dotted in classes:
        cls = import_dotted(dotted)
        problems = _check(getattr(api, proto), [(cls.__name__, cls)])
        if problems:
            failures.append(f"{cls.__name__} vs {proto}:\n  " + "\n  ".join(problems))
    assert not failures, "\n".join(failures)


def test_every_net_type_has_a_protocol_or_is_listed_untyped():
    covered = {t for t, *_ in MAPPED} | {t for t, *_ in PLAIN} | UNTYPED
    missing = [t.name for t in NetType if t not in covered]
    assert not missing, f"NetType members with no protocol row here: {missing}"


def test_protocols_are_exported():
    import lager
    for name in api.__all__:
        assert getattr(lager, name) is getattr(api, name), f"lager.{name} is not exported"


def test_net_get_overloads_name_each_protocol():
    """Net.get's overloads return the protocol listed here for each type."""
    if not hasattr(typing, "get_overloads"):
        pytest.skip("typing.get_overloads needs Python 3.11")
    hints = {}
    for overload in typing.get_overloads(netmod.Net.get.__func__):
        sig = inspect.signature(getattr(overload, "__func__", overload))
        hints[sig.parameters["type"].annotation] = sig.return_annotation
    assert hints, "Net.get has no overloads"
    expected = {t: p for t, p, *_ in MAPPED} | {t: p for t, p, _c in PLAIN}
    for net_type, proto in expected.items():
        want = f"Literal[NetType.{net_type.name}]"
        match = [ret for ann, ret in hints.items() if str(ann).endswith(want)]
        assert match, f"no Net.get overload for {want}"
        assert str(match[0]).endswith(proto), f"{want} -> {match[0]}, expected {proto}"
