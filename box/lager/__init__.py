# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Lager Box Python API.

This is the main entry point for the Lager hardware control library.
It provides access to all hardware control functionality organized into
logical groups:

Module Groups:
    lager.power     - Power equipment (supply, battery, solar, eload)
    lager.io        - I/O devices (adc, dac, gpio)
    lager.measurement - Measurement instruments (scope, thermocouple, watt)
    lager.protocols - Communication protocols (uart, ble, wifi)
    lager.automation - Automation hardware (arm, usb_hub, webcam)
    lager.debug     - Embedded debugging (J-Link, OpenOCD, GDB)

Core Classes:
    Net, NetType    - PCB net abstraction for test points
    Hexfile, Binfile - Firmware file handling
    Interface, Transport - Debug interface configuration

Example usage:
    # High-level API
    from lager import Net, NetType
    from lager.power.supply import voltage, enable

    # Set power supply to 3.3V
    voltage('VBAT', 3.3)
    enable('VBAT')

    # Read ADC
    from lager.io.adc import read
    value = read('my-adc-net')
"""

from __future__ import annotations

# =============================================================================
# Core Module Exports
# =============================================================================
from .core import (
    Interface,
    Transport,
    OutputEncoders,
    output,
    lager_excepthook,
    restore_excepthook,
    install_excepthook,
    Hexfile,
    Binfile,
    read_adc,
    get_available_instruments,
    get_saved_nets,
    LAGER_HOST,
)

# =============================================================================
# Interactive breakpoints
# =============================================================================
from .breakpoint import pause

# =============================================================================
# Run record: facts only the script knows
# =============================================================================
from .run_assertions import output_dir, record_value

# =============================================================================
# Net Abstraction (test points/signals)
# =============================================================================
from .nets.net import Net, NetType, InvalidNetError, SetupFunctionRequiredError
# Typed, read-only reads of the bench: each net's wiring and safety limits.
from . import bench
# The typed surface of each net type (what Net.get returns), for type hints.
from .nets.api import (
    ADCNet,
    ActuateNet,
    AnalogNet,
    ArmNet,
    AudioNet,
    BatteryNet,
    BleSnifferNet,
    ConsoleLine,
    ConsoleMatch,
    DACNet,
    DMMNet,
    DebugNet,
    ELoadNet,
    EnergyAnalyzerNet,
    GPIONet,
    HsmNet,
    IdNet,
    I2CNet,
    LogicNet,
    PowerSupplyNet,
    RotationNet,
    RouterNet,
    SPINet,
    SolarNet,
    ThermocoupleNet,
    UARTConsole,
    UARTNet,
    UsbNet,
    WattMeterNet,
    WebcamNet,
    WifiNet,
)

# =============================================================================
# Exception Classes (from automation.usb_hub)
# =============================================================================
from .automation.usb_hub import (
    USBBackendError,
    LibraryMissingError,
    DeviceNotFoundError,
    PortStateError,
    HubOperationTimeout,
)

# =============================================================================
# The backend exception hierarchy (lager.exceptions)
#
# Every instrument and probe failure is a LagerBackendError, so one
# `except LagerBackendError` catches them all, and an uncaught one whose
# `bench_fault` is true ends a `lager python` script with exit 12. The four
# names above keep meaning the USB hub's classes (themselves LagerBackendError
# subclasses); lager.exceptions' own classes of those names stay reachable as
# lager.exceptions.<name>.
# =============================================================================
from .exceptions import (
    LagerBackendError,
    DebugBackendError,
    SupplyBackendError,
    BatteryBackendError,
    SolarBackendError,
    AudioBackendError,
    ELoadBackendError,
    ThermocoupleBackendError,
    DMMBackendError,
    BleSnifferBackendError,
    WattBackendError,
    ADCBackendError,
    DACBackendError,
    GPIOBackendError,
    UARTBackendError,
    SPIBackendError,
    I2CBackendError,
    EnergyAnalyzerBackendError,
    HsmBackendError,
)
from .core import is_bench_fault

# =============================================================================
# __all__ Export List
# =============================================================================
__all__ = [
    # Core enums and classes
    "Interface",
    "Transport",
    "OutputEncoders",
    "Hexfile",
    "Binfile",
    # Core functions
    "output",
    "lager_excepthook",
    "restore_excepthook",
    "install_excepthook",
    "read_adc",
    "get_available_instruments",
    "get_saved_nets",
    # Core constants
    "LAGER_HOST",
    # Run record
    "record_value",
    "output_dir",
    # Interactive breakpoints
    "pause",
    # PCB Net abstraction
    "Net",
    "NetType",
    "InvalidNetError",
    "SetupFunctionRequiredError",
    # Net reads (lager.bench.net(), lager.bench.nets())
    "bench",
    # Typed net protocols (lager.nets.api)
    "ADCNet",
    "ActuateNet",
    "AnalogNet",
    "ArmNet",
    "AudioNet",
    "BatteryNet",
    "BleSnifferNet",
    "ConsoleLine",
    "ConsoleMatch",
    "DACNet",
    "DMMNet",
    "DebugNet",
    "ELoadNet",
    "EnergyAnalyzerNet",
    "GPIONet",
    "HsmNet",
    "IdNet",
    "I2CNet",
    "LogicNet",
    "PowerSupplyNet",
    "RotationNet",
    "RouterNet",
    "SPINet",
    "SolarNet",
    "ThermocoupleNet",
    "UARTConsole",
    "UARTNet",
    "UsbNet",
    "WattMeterNet",
    "WebcamNet",
    "WifiNet",
    # Exception classes (backward compatibility)
    "USBBackendError",
    "LibraryMissingError",
    "DeviceNotFoundError",
    "PortStateError",
    "HubOperationTimeout",
    # The backend exception hierarchy
    "LagerBackendError",
    "DebugBackendError",
    "SupplyBackendError",
    "BatteryBackendError",
    "SolarBackendError",
    "AudioBackendError",
    "ELoadBackendError",
    "ThermocoupleBackendError",
    "DMMBackendError",
    "BleSnifferBackendError",
    "WattBackendError",
    "ADCBackendError",
    "DACBackendError",
    "GPIOBackendError",
    "UARTBackendError",
    "SPIBackendError",
    "I2CBackendError",
    "EnergyAnalyzerBackendError",
    "HsmBackendError",
    "is_bench_fault",
]