# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The supply and battery API references name methods a script can call.

``Net.get(name, type=NetType.PowerSupply)`` returns a ``Net``. Its
``__getattr__`` goes to a per-instrument function mapper (``nets/mappers``),
and the mapper's ``__getattr__`` goes over RPC to the driver that
``hardware_service`` builds. So a name resolves, in order, on:

1. the ``Net`` class,
2. the mapper class,
3. the driver class.

The MCP reference used to be introspected from the ``SupplyNet`` /
``BatteryNet`` driver ABCs. That skipped step 2, where the supply mappers
shadow ``voltage()`` / ``current()`` as measured reads that take no argument,
so agents were told to call ``voltage(value)``, which raises ``TypeError``.

These tests build a real ``Net`` for every instrument family ``mapper_factory``
handles. They resolve each listed method by those three steps, without
calling any ``__getattr__`` (that answers any name), and bind the listed
signature to the callable they find. The source of truth checked is both the
MCP ``API_REFERENCE`` and the bundled skill's ``python-api.md`` table.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

from lager.mcp.data.api_reference import API_REFERENCE, _DRIVER_CLASSES

netmod = pytest.importorskip("lager.nets.net")
from lager.nets.constants import NetType  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
PYTHON_API_MD = REPO / "cli" / "agent" / "skill" / "lager" / "references" / "python-api.md"

#: (reference key, NetType, saved-net role, instrument string, driver class).
#: The driver class is what ``hardware_service`` builds for that family's
#: device name; ``test_driver_table_matches_hardware_service`` checks it.
FAMILIES = [
    ("PowerSupply", NetType.PowerSupply, "power-supply", "Keithley_2281S",
     "lager.power.supply.keithley.Keithley2281S"),
    ("PowerSupply", NetType.PowerSupply, "power-supply", "Rigol_DP821",
     "lager.power.supply.rigol_dp800.RigolDP800"),
    ("PowerSupply", NetType.PowerSupply, "power-supply", "Rigol_DP711",
     "lager.power.supply.rigol_dp700.RigolDP700"),
    ("PowerSupply", NetType.PowerSupply, "power-supply", "Siglent_SPD1168X",
     "lager.power.supply.siglent_spd1000.SiglentSPD1000X"),
    ("PowerSupply", NetType.PowerSupply, "power-supply", "EA_PSB_10060-60",
     "lager.power.supply.ea.EA"),
    ("PowerSupply", NetType.PowerSupply, "power-supply", "Keysight_E36312A",
     "lager.power.supply.keysight_e36000.KeysightE36000"),
    ("Battery", NetType.Battery, "battery", "Keithley_2281S",
     "lager.power.battery.keithley.KeithleyBattery"),
]
IDS = [f"{ref}-{instr}" for ref, _t, _r, instr, _d in FAMILIES]


def _import(dotted):
    mod_name, _, cls_name = dotted.rpartition(".")
    mod = __import__(mod_name, fromlist=[cls_name])
    return getattr(mod, cls_name)


@pytest.fixture
def make_net(monkeypatch):
    def build(net_type, role, instrument):
        saved = [{
            "name": "N1", "role": role, "instrument": instrument,
            "address": "USB0::0x0000::0x0000::TEST::INSTR", "pin": 1,
        }]
        monkeypatch.setattr(netmod.Net, "get_local_nets", classmethod(lambda cls: saved))
        net = netmod.Net.get("N1", type=net_type)
        assert net is not None, f"Net.get built nothing for {instrument}"
        return net
    return build


def _class_attr(cls, name):
    """``name`` as defined on ``cls`` or a base, without ``__getattr__``."""
    for klass in cls.__mro__:
        if name in vars(klass):
            return vars(klass)[name]
    return None


def _resolve(net, driver_cls, name):
    """(where, callable) for ``net.<name>``, following the runtime order."""
    for where, cls in (("Net", type(net)), ("mapper", type(net.device)),
                       ("driver", driver_cls)):
        found = _class_attr(cls, name)
        if found is not None:
            return where, found
    return None, None


def _listed_params(sig):
    """The parameters of a listed signature string such as ``soc(percent: float | None = None)``."""
    head = sig.split("->", 1)[0].strip()
    fn = ast.parse(f"def {head}: pass").body[0]
    assert isinstance(fn, ast.FunctionDef)
    args = fn.args.args
    n_defaults = len(fn.args.defaults)
    required = len(args) - n_defaults
    return required, len(args)


def _check_binds(func, name, sig):
    """The callable accepts the listed arguments and requires no others."""
    target = inspect.signature(func)
    required, total = _listed_params(sig)
    try:
        target.bind(None, *range(total))   # every listed argument
        target.bind(None, *range(required))  # only the required ones
    except TypeError as exc:
        return f"{name}: listed as {sig!r}, but the method is {name}{target} ({exc})"
    return None


def _md_methods(type_name):
    """``[(name, sig)]`` from the python-api.md table row for ``type_name``."""
    text = PYTHON_API_MD.read_text()
    row = next(line for line in text.splitlines()
               if line.startswith(f"| `{type_name}` |"))
    cell = row.split("|")[2]
    out = []
    for call in re.findall(r"`([a-z_]+\([^`]*\))`", cell):
        name = call.split("(", 1)[0]
        inner = call[len(name) + 1:-1]
        # The table writes example arguments (`set_voltage(v)`, `soc(pct)`);
        # each becomes one positional parameter.
        params = ", ".join(f"a{i}" for i, a in enumerate(inner.split(",")) if a.strip())
        out.append((name, f"{name}({params})"))
    assert out, f"no methods parsed from python-api.md row {type_name}"
    return out


def _sources(ref):
    yield "API_REFERENCE", [(m["name"], m["sig"]) for m in API_REFERENCE[ref]["methods"]]
    yield "python-api.md", _md_methods(ref)


@pytest.mark.parametrize("ref,net_type,role,instrument,driver", FAMILIES, ids=IDS)
def test_listed_methods_exist_on_what_net_get_returns(make_net, ref, net_type, role,
                                                      instrument, driver):
    net = make_net(net_type, role, instrument)
    driver_cls = _import(driver)
    problems = []
    for source, methods in _sources(ref):
        for name, sig in methods:
            where, func = _resolve(net, driver_cls, name)
            if func is None:
                problems.append(f"[{source}] {name}: not on Net, "
                                f"{type(net.device).__name__} or {driver_cls.__name__}")
                continue
            if isinstance(func, (staticmethod, classmethod)):
                func = func.__func__
            bad = _check_binds(func, name, sig)
            if bad:
                problems.append(f"[{source}] ({where}) {bad}")
    assert not problems, f"{instrument} ({ref}):\n" + "\n".join(problems)


@pytest.mark.parametrize("ref,net_type,role,instrument,driver", FAMILIES, ids=IDS)
def test_driver_table_matches_hardware_service(make_net, ref, net_type, role,
                                               instrument, driver):
    """The driver class above is the one ``/invoke`` builds, unwrapped as-is."""
    hardware_service = pytest.importorskip("lager.hardware_service")
    net = make_net(net_type, role, instrument)
    device_name = net.device.device.device_name
    module = None
    for path in hardware_service.device_import_paths(device_name):
        try:
            module = __import__(path, fromlist=["_"])
            break
        except ModuleNotFoundError:
            continue
    assert module is not None, f"no module for device {device_name!r}"
    driver_cls = _import(driver)
    assert getattr(module, driver_cls.__name__, None) is driver_cls, (
        f"{device_name!r} resolves to {module.__name__}, which does not "
        f"provide {driver}")
    # hardware_service replaces the driver with ``driver.device`` when that is
    # a non-callable attribute. None of these drivers sets one, so calls the
    # mapper forwards reach the driver class checked above.
    assert not re.search(r"self\.device\s*=", inspect.getsource(driver_cls)), (
        f"{driver} sets self.device: /invoke would call the low-level object")


@pytest.mark.parametrize("ref", ["PowerSupply", "Battery"])
def test_supply_and_battery_are_curated_not_introspected(ref):
    """Introspecting SupplyNet/BatteryNet put the wrong calling convention back."""
    assert ref not in _DRIVER_CLASSES
    assert "source_module" not in API_REFERENCE[ref]


def test_supply_voltage_is_a_read():
    """The exact entry that was wrong: voltage() takes no argument."""
    voltage = next(m for m in API_REFERENCE["PowerSupply"]["methods"]
                   if m["name"] == "voltage")
    assert _listed_params(voltage["sig"]) == (0, 0)
    names = {m["name"] for m in API_REFERENCE["PowerSupply"]["methods"]}
    assert {"set_voltage", "set_current", "power", "is_ocp", "is_ovp"} <= names
