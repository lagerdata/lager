# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
A failed irradiance or resistance set on the EA solar simulator
(box/lager/power/solar/ea.py) must raise, not report success.

Both setters stop the PV simulation, write the new parameter, and restart
it. They used to catch every exception from that sequence and return a
value anyway: irradiance returned the requested value (or the last one
stored), and resistance returned whatever the instrument read back. A VISA
timeout on the write therefore printed as a successful set, while the
instrument kept its old setting and could be left with the simulation
stopped.
"""

import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _make_module(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__getattr__ = lambda attr: MagicMock()  # type: ignore[method-assign]
    return mod


for _dep in ('pyvisa', 'pyvisa.constants', 'pyvisa_py'):
    if _dep not in sys.modules:
        sys.modules[_dep] = _make_module(_dep)

_BOX_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box')
)
if _BOX_ROOT not in sys.path:
    sys.path.insert(0, _BOX_ROOT)

from lager.power.solar import ea  # noqa: E402
from lager.power.solar.solar_net import SolarBackendError  # noqa: E402


class _Instr:
    """Fake VISA resource: queries answer from a table, chosen writes fail."""

    def __init__(self, fail_on=None):
        self.fail_on = fail_on
        self.writes = []

    def query(self, cmd):
        if cmd.startswith("FUNCtion:PHOTovoltaics:STATe?"):
            return "RUN"
        if cmd.startswith("FUNCtion:PHOTovoltaics:STANdard:OCVoltage?"):
            return "40.0 V"
        if cmd.startswith("FUNCtion:PHOTovoltaics:STANdard:SCCurrent?"):
            return "4.0 A"
        if cmd.startswith("SYSTem:ERRor?"):
            return "0,No error"
        return "0"

    def write(self, cmd):
        if self.fail_on and cmd.startswith(self.fail_on):
            raise OSError("VI_ERROR_TMO: timeout expired")
        self.writes.append(cmd)


def _driver(instr):
    drv = ea.EA.__new__(ea.EA)
    drv.instr = instr
    drv._connected = True
    return drv


@patch.object(ea.time, "sleep", lambda _s: None)
class IrradianceSetTests(unittest.TestCase):
    def test_success_returns_requested_value(self):
        drv = _driver(_Instr())
        self.assertEqual(drv.irradiance(800.0), "800.0")

    def test_failed_write_raises(self):
        drv = _driver(_Instr(fail_on="FUNCtion:PHOTovoltaics:IRRadiation"))
        with self.assertRaises(SolarBackendError):
            drv.irradiance(800.0)

    def test_failed_write_does_not_store_requested_value(self):
        drv = _driver(_Instr(fail_on="FUNCtion:PHOTovoltaics:IRRadiation"))
        drv._current_irradiance = 1000.0
        with self.assertRaises(SolarBackendError):
            drv.irradiance(800.0)
        self.assertEqual(drv._current_irradiance, 1000.0)


@patch.object(ea.time, "sleep", lambda _s: None)
class ResistanceSetTests(unittest.TestCase):
    def test_success_returns_requested_value(self):
        drv = _driver(_Instr())
        self.assertEqual(drv.resistance(5.0), "5.00")
        self.assertIn("FUNCtion:PHOTovoltaics:STANdard:SCCurrent 8.000",
                      drv.instr.writes)

    def test_failed_write_raises(self):
        drv = _driver(_Instr(fail_on="FUNCtion:PHOTovoltaics:STANdard:SCCurrent"))
        with self.assertRaises(SolarBackendError):
            drv.resistance(5.0)


if __name__ == "__main__":
    unittest.main()
