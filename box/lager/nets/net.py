# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import os
import re
import sys
import json
import threading
import traceback
from typing import TYPE_CHECKING, Any, Dict, List, Literal, overload

logger = logging.getLogger(__name__)

import requests  # used by get_state(); safe to keep

from . import scope_migration
from .device import Device
from .mux import Mux
from .constants import HARDWARE_PORT, NetType
from .defines import (
    TriggerType,
    TriggerStatus,
    TriggerCoupling,
    TriggerMode,
    TriggerEdgeSlope,
    TriggerSlopeCondition,
    TriggerSlopeWindow,
    TriggerPulseCondition,
    TriggerUARTCondition,
    TriggerUARTParity,
    TriggerI2CCondition,
    TriggerI2CDirection,
    TriggerSPICondition,
    TriggerSPISlope,
    TriggerSPICSMode,
    TriggerCANCondition,
    TriggerCANSigType,
    SimMode,
    Mode,
)
from .mappers import (
    RigolMSO5000AnalogMapper,
    RigolMSO5000LogicMapper,
    RigolDP800FunctionMapper,
    RigolDL3000FunctionMapper,
    KeithleyBatteryFunctionMapper,
    KeithleyPowerSupplyFunctionMapper,
    PassthroughFunctionMapper,
    EAMapper,
    KeysightE36000FunctionMapper,
)

# -------- debug net import (backward compatibility re-export) --------
from .debug_net import DebugNet, _NullDebug, make_debug, _debug_available
from lager.exceptions import LagerBackendError

if TYPE_CHECKING:
    from . import api
    from ..bench import NetMetadata

# LabJack UD series (U3/U6). Matched explicitly rather than by a bare
# "labjack" test, because the LabJack branches below are the fallback for
# an unknown or empty instrument and that fallback is a T7 -- which speaks
# LJM, a library the UD devices do not implement at all.
_UD_RE = re.compile(r"labjack[_\-\s]*u[36]", re.IGNORECASE)

from ..io.gpio.labjack_t7 import LabJackGPIO
from ..io.gpio.labjack_ud import LabJackUDGPIO
from ..io.gpio.usb202 import USB202GPIO
from ..io.gpio.ft232h_gpio import FT232HGPIO

def _ftdi_address_parts(address):
    """Split an FTDI net address into ``(serial, pid, url)``.

    The address is normally a VISA string, ``USB0::0x0403::0x6011::FT123::INSTR``.
    Its PID was previously dropped on the floor, which is why every FTDI net
    was opened as an FT232H regardless of what the chip actually was.

    A raw ``ftdi://...`` address is handed back as *url* and used verbatim.
    It used to be recognised as "not a serial" and then discarded, with the
    hardcoded URL rebuilt over the top of it -- so a user who spelled out
    exactly which device they wanted was silently ignored.
    """
    address = address or ''
    if address.startswith('ftdi://'):
        return None, None, address
    if '::' in address:
        parts = address.split('::')
        pid = parts[2] if len(parts) >= 3 else None
        serial = parts[3] if len(parts) >= 4 and parts[3] else None
        return serial, pid, None
    return (address or None), None, None


from ..io.gpio.aardvark_gpio import AardvarkGPIO
from ..io.gpio.ykush3_gpio import YKUSH3GPIO
from ..io.adc.labjack_t7 import LabJackADC
from ..io.adc.labjack_ud import LabJackUDADC
from ..io.adc.usb202 import USB202ADC
from ..io.dac.labjack_t7 import LabJackDAC
from ..io.dac.labjack_ud import LabJackUDDAC
from ..io.dac.usb202 import USB202DAC
from ..measurement.thermocouple.phidget import PhidgetThermocouple
from ..measurement.watt.yocto_watt import YoctoWatt
from ..measurement.watt.joulescope_js220 import JoulescopeJS220
from ..measurement.energy_analyzer.joulescope_energy import JoulescopeEnergyAnalyzer
from ..measurement.watt.ppk2_watt import PPK2Watt
from ..measurement.energy_analyzer.ppk2_energy import PPK2EnergyAnalyzer
from ..automation.arm.rotrics import Dexarm
from ..rotation import Rotation
from ..actuate import Actuate
from ..protocols.wifi import Wifi
from ..protocols.mikrotik.router import MikroTikRouter
from ..protocols.uart.uart_net import (
    UARTNet,
    usb_identity_for_net_record,
    live_uart_path,
    listed_with_live_path,
    has_durable_identity,
)
from ..protocols.spi.spi_net import SPINet
from ..protocols.i2c.i2c_net import I2CNet
from ..automation.usb_hub.usb_net_wrapper import USBNetWrapper
from ..automation.webcam.webcam_net_wrapper import WebcamNetWrapper
from ..cache import get_nets_cache


# ------------------------------- constants -------------------------------

LOCAL_NETS_PATH = "/etc/lager/saved_nets.json"


# ------------------------------ HTTP helpers -----------------------------

def get_state() -> Dict[str, Any]:
    resp = requests.get(f"http://hardware:{HARDWARE_PORT}/equipment")
    resp.raise_for_status()
    return resp.json()


# ------------------------------- mappers --------------------------------

def _scope_device_info(record):
    """What hardware_service is told about a PicoScope net.

    Exactly what the `lager scope` route tells it: the net's name, from which
    ``scope_hs`` reads back the channel it is wired to, and the unit's
    identity, which is the lock every net on that unit shares. Not the
    address: hardware_service caches one driver per address, so every channel
    net on a unit shared the driver built for whichever was used first, and a
    call that takes its channel from the driver ran on that net's channel.
    """
    from .device_identity import physical_device_id

    instrument = record.get("instrument") or ""
    return {
        "name": record.get("name") or record.get("net"),
        "instrument": instrument,
        "device_id": physical_device_id(record.get("role") or "scope", instrument, record),
    }


def mapper_factory(net, device_type, net_info):
    if isinstance(device_type, str) and '::' in device_type:
        # VISA resource string passed as device_type; resolve via instrument field or USB vendor ID
        instrument = (net_info.get('instrument') or '') if isinstance(net_info, dict) else ''
        instr = instrument.lower()
        addr  = device_type.lower()
        if 'keithley' in instr or '0x05e6' in addr:
            device_type = 'keithley'
        elif 'rigol_dp7' in instr or instr.startswith('dp7'):
            device_type = 'rigol_dp700'
        elif 'rigol_dp' in instr or instr.startswith('dp8') or '0x1ab1' in addr:
            device_type = 'rigol_dp800'
        elif 'rigol_dl' in instr or 'dl3000' in instr:
            device_type = 'rigol_dl3000'
        elif 'pel30' in re.sub(r'[\s_-]', '', instr):
            device_type = 'gwinstek_pel3000'
        elif 'keysight' in instr and 'e36' in instr:
            device_type = 'keysight_e36000'
        elif 'siglent_spd1' in instr:
            device_type = 'siglent_spd1000'
        else:
            raise TypeError(f"Invalid mapper type {device_type}")

    if device_type == "rigol_mso5000":
        if net.type == NetType.Analog:
            return RigolMSO5000AnalogMapper(net, Device(device_type, net_info))
        elif net.type == NetType.Logic:
            return RigolMSO5000LogicMapper(net, Device(device_type, net_info))
    elif device_type == "picoscope_2000":
        # The backend is `scope_hs`, not `picoscope_2000`: there is no module
        # by the latter name, so the PassThroughMapper this used to return
        # failed every call with "Hardware module not found". `scope_hs` is
        # the same factory the CLI drives, which picks the PicoScope or Rigol
        # driver from the net's instrument string.
        from .mappers.picoscope import PicoScopeAnalogMapper
        return PicoScopeAnalogMapper(net, Device("scope_hs", _scope_device_info(net_info)))
    elif device_type in ("rigol_dp800", "rigol_dp800_2", "rigol_dp700", "siglent_spd1000"):
        # DP700 (DP711/DP712) and Siglent SPD1000X expose the same method
        # surface as the DP800 backend, so they reuse the DP800 function
        # mapper. The device_type is forwarded to hardware_service as the
        # module name (lager.power.supply.*).
        return RigolDP800FunctionMapper(net, Device(device_type, net_info))
    elif device_type in ("rigol_dl3000", "rigol_dl3021", "gwinstek_pel3000"):
        # The PEL-3000 exposes the same method surface as the DL3021, so it
        # reuses the DL3000 function mapper; methods only it has (von,
        # protection_status, errors) pass through the mapper's __getattr__.
        from .mappers.rigol_dl3000 import RigolDL3000FunctionMapper
        return RigolDL3000FunctionMapper(net, Device(device_type, net_info))
    elif device_type in ("keithley", "keithley_2", "keithley_3"):
        if net.type == NetType.Battery:
            # Use unique device name for battery to avoid import conflict with supply
            return KeithleyBatteryFunctionMapper(net, Device("keithley_battery", net_info))
        elif net.type == NetType.PowerSupply:
            return KeithleyPowerSupplyFunctionMapper(net, Device(device_type, net_info))
        else:
            raise ValueError(f"Invalid device type `{device_type}` for keithley")
    elif device_type.startswith("ea"):
        return EAMapper(net, Device(device_type, net_info))
    elif device_type == "keysight_e36000":
        return KeysightE36000FunctionMapper(net, Device(device_type, net_info))
    raise TypeError(f"Invalid mapper type {device_type}")


# ------------------------------- errors ---------------------------------

class InvalidNetError(LagerBackendError):
    """No saved net has this name (and type).

    Part of the :class:`~lager.exceptions.LagerBackendError` hierarchy, so
    ``except LagerBackendError`` catches it, but it is the script's mistake
    and not the bench's: ``bench_fault`` is False, and an uncaught one still
    exits 1. ``args[0]`` is the net name, as before.
    """
    bench_fault = False

    def __init__(self, name, *args):
        Exception.__init__(self, name, *args)
        self.device = None
        self.backend = None

    def __str__(self):
        return f"Invalid Net: {self.args[0]}"
    def __repr__(self):
        return str(self)


class SetupFunctionRequiredError(Exception):
    def __str__(self):
        return f"Setup function required for Net {self.args[0]} (type {self.args[1]})"
    def __repr__(self):
        return str(self)


# ------------------------------- helpers --------------------------------

def _ensure_dir(path: str) -> None:
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)


def _load_json_file(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return []


def _atomic_write_json(path: str, payload: Any) -> None:
    """Replace ``path`` with ``payload``; a reader sees the old file or the new.

    The temporary file is this writer's own. With one shared name, two
    processes writing at once -- as every service does when it migrates the
    nets after an upgrade -- could truncate the file the other had just moved
    into place, and a reader then found it half written, which reads as no
    nets at all.
    """
    _ensure_dir(path)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        # Clean up temp file if something went wrong
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def channel_name_to_number(name):
    if isinstance(name, int):
        return name
    try:
        return int(name, 10)
    except ValueError:
        pass

    if name not in ("A", "B", "C", "D"):
        raise ValueError(f"Invalid channel: {name}")
    return ord(name) - ord("A") + 1


def channel_num(mux, mapping):
    point = mux["scope_points"][0][1]
    if mux["role"] == "analog":
        return ord(point) - ord("A") + 1
    if mux["role"] == "logic":
        return int(point)
    try:
        numeric = int(point, 10)
        return numeric
    except ValueError:
        return ord(point) - ord("A") + 1


# --------------------------------- Net ----------------------------------

class Net:
    # ---------- saved nets file (used by TUI and `lager nets`) ----------

    @classmethod
    def get_local_nets(cls) -> List[Dict[str, Any]]:
        """Get all saved nets using cached lookup.

        Old scope nets are converted on the way past. `role: "scope"` used to
        mean a channel and now means the instrument, so a box saved before
        that change describes something different from what it says; doing it
        here rather than at startup covers every reader, including the ones
        that run before any service does.
        """
        nets = get_nets_cache().get_nets()
        if not scope_migration.needs_migration(nets):
            return nets

        migrated, changed = scope_migration.migrate(nets)
        if changed:
            try:
                cls.save_local_nets(migrated)
            except Exception as e:
                # A read must still answer on a box where the config is not
                # writable; the conversion just runs again next time.
                logger.warning("could not persist scope net migration: %s", e)
        return migrated

    @classmethod
    def save_local_nets(cls, nets: List[Dict[str, Any]]) -> None:
        if not isinstance(nets, list):
            nets = []
        _atomic_write_json(LOCAL_NETS_PATH, nets)
        # Invalidate cache so next access sees the new data
        get_nets_cache().invalidate()

    @classmethod
    def filter_nets(cls, all_nets, name, role=None):
        if role is None:
            return [net for net in all_nets if net.get("name") != name]
        return [net for net in all_nets if not (net.get("name") == name and net.get("role") == role)]

    @classmethod
    def delete_local_net(cls, name, role=None) -> bool:
        local_nets = cls.get_local_nets()
        new_nets = cls.filter_nets(local_nets, name, role)
        changed = (len(new_nets) != len(local_nets))
        if changed:
            cls.save_local_nets(new_nets)
        return changed

    @classmethod
    def delete_all_local_nets(cls) -> bool:
        cls.save_local_nets([])
        return True

    @classmethod
    def rename_local_net(cls, old_name: str, new_name: str) -> bool:
        local_nets = cls.get_local_nets()
        changed = False
        renamed_net_role = None
        for n in local_nets:
            if n.get("name") == old_name:
                n["name"] = new_name
                renamed_net_role = n.get("role")
                changed = True
        if changed:
            cls.save_local_nets(local_nets)

            # If we renamed a webcam net, also rename any active webcam stream
            if renamed_net_role == "webcam":
                try:
                    from ..automation.webcam import rename_stream
                    rename_stream(old_name, new_name)
                except Exception:
                    # Don't fail the net rename if webcam rename fails
                    # (e.g., webcam module not available, stream not active)
                    pass
        return changed

    @classmethod
    def save_local_net(cls, data: Dict[str, Any]) -> None:
        # UART nets: record a durable USB identity snapshot alongside the pin.
        # A raw /dev/tty* number does not survive USB re-enumeration; the
        # snapshot (vid/pid + serial or physical port + interface) does. Pin
        # is left byte-for-byte unchanged so scanner/TUI matching keeps
        # working. Best-effort: device unplugged at save time -> no field.
        if data.get("role") == "uart" and not data.get("usb_identity"):
            ident = usb_identity_for_net_record(data)
            if ident:
                data["usb_identity"] = ident
        # live_path is a display-only annotation added by list_saved; never
        # persist it (a client round-tripping a listed record would otherwise
        # freeze a point-in-time tty number into the config).
        data.pop("live_path", None)
        data.pop("live_identity", None)

        # normalize minimal mapping info expected elsewhere
        pin = data.get("pin", 0)
        mapping = {"net": data["name"], "pin": pin, "location": str(pin)}
        if data.get("address"):
            mapping["device_override"] = data["address"]
        if data.get("serial") is not None:
            mapping["serial"] = data.get("serial")
        if data.get("port"):
            mapping["port"] = data.get("port")
        if data.get("channel_key"):
            mapping["channel_key"] = data.get("channel_key")
        data["mappings"] = [mapping]
        data["scope_points"] = [[pin, str(pin)]]

        local_nets = cls.get_local_nets()
        # de-dup by name+role
        filtered = [n for n in local_nets if not (n.get("name") == data["name"] and n.get("role") == data.get("role"))]
        filtered.append(data)
        cls.save_local_nets(filtered)

    # ---------- hardware/env nets (historical list_all behavior) ----------

    @classmethod
    def list_all_from_env(cls) -> List[Dict[str, Any]]:
        """
        Historical behavior: list nets from LAGER_MUXES env (if provided by the launcher).
        Returns [{'name', 'role', 'channel'}, ...]
        """
        muxes = []
        try:
            muxes = json.loads(os.getenv("LAGER_MUXES", "[]"))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            muxes = []

        output = []
        for mux in muxes:
            for mapping in mux.get("mappings", []):
                channel = channel_num(mux, mapping)
                output.append({"name": mapping.get("net"), "role": mux.get("role"), "channel": channel})
        return output

    @classmethod
    def list_saved(cls) -> List[Dict[str, Any]]:
        """
        What the TUI expects: list of nets persisted on the box.
        """
        nets = cls.get_local_nets()
        # Annotate uart nets that carry a durable identity (usb_identity or a
        # /dev/serial/by-* pin) with the node their device owns right now, so
        # displays show reality after a re-enumeration shuffles tty numbers.
        # A stored raw /dev/tty* path is also reported as that live node:
        # after a re-enumeration the stored number can belong to another
        # port, and clients compare it with the scan to tell which ports are
        # taken. The file is not rewritten here.
        # live_path=None means the device is currently absent. Copies, not
        # in-place: get_local_nets() returns the cached records.
        out: List[Dict[str, Any]] = []
        for n in nets:
            if n.get("role") == "uart" and has_durable_identity(n):
                n = {**n, "live_path": live_uart_path(n)}
                # The listing is what every client reads: show the path the
                # net's device has now, not a stored one that went stale.
                n = listed_with_live_path(n)
            out.append(n)
        return out

    # ---------- factory ----------
    @classmethod
    def get_from_saved_json(cls, name, role):
        saved_nets = cls.get_local_nets()

        def _norm_pin(item):
            pin = item.get("pin") or item.get("channel")
            try:
                return int(pin)
            except Exception:
                return pin

        def _get_location(item):
            loc = item.get("location")
            if loc is None:
                mappings = item.get("mappings") or []
                if mappings and isinstance(mappings[0], dict):
                    loc = mappings[0].get("location")
            # Fall back to "address" if no "location" set.
            # Needed for instruments (e.g. PPK2) whose address IS the location.
            if loc is None:
                loc = item.get("address")
            return loc

        for item in saved_nets:
            # Skip nets with unknown roles (e.g., webcam) that aren't in NetType enum
            try:
                item_role = NetType.from_role(item['role'])
            except KeyError:
                continue
            if name == item.get("name") and role and role == item_role:
                if role == NetType.PowerSupply:
                    net = cls.__new__(cls)
                    net.name = name

                    # Get channel/pin from item
                    channel = _norm_pin(item)

                    # Set mapping to item's mappings if available, otherwise create a simple one
                    mappings = item.get("mappings", [])
                    if mappings and isinstance(mappings, list) and len(mappings) > 0:
                        net.mapping = mappings[0]
                    else:
                        net.mapping = {"net": name, "pin": channel}

                    net.type = NetType.PowerSupply
                    instrument_lower = item['instrument'].lower()
                    if 'keithley' in instrument_lower:
                        net.device_type = 'keithley'
                    elif 'rigol_dp7' in instrument_lower or instrument_lower.startswith('dp7'):
                        # DP700 series (DP711/DP712) — single-channel RS-232 supply.
                        net.device_type = 'rigol_dp700'
                    elif 'rigol_dp' in instrument_lower or instrument_lower.startswith('dp8'):
                        # Covers DP800, DP821, DP831, etc.
                        net.device_type = 'rigol_dp800'
                    elif 'rigol_dl' in instrument_lower or 'dl3000' in instrument_lower:
                        net.device_type = 'rigol_dl3000'
                    elif 'keysight' in instrument_lower and 'e36' in instrument_lower:
                        # Covers all E36xxx series: E36233A (E36200), E36311A/E36312A/E36313A (E36300)
                        net.device_type = 'keysight_e36000'
                    elif 'siglent_spd1' in instrument_lower:
                        # SPD1000X (SPD1168X / SPD1305X) - single-channel.
                        net.device_type = 'siglent_spd1000'
                    elif 'ea' in instrument_lower:
                        net.device_type = 'ea'
                    else:
                        raise RuntimeError(f'Unknown power supply device type: {item["instrument"]}')

                    # Set channel and mux - for power supplies, use the channel directly
                    net.channel = channel
                    net.mux = None  # Power supplies don't use mux

                    net.setup_commands = []
                    net.teardown_function = None
                    net.setup_function = None
                    net.device = mapper_factory(net, net.device_type, item)
                    return net

                if role == NetType.ELoad:
                    net = cls.__new__(cls)
                    net.name = name

                    # Get channel/pin from item
                    channel = _norm_pin(item)

                    # Set mapping to item's mappings if available, otherwise create a simple one
                    mappings = item.get("mappings", [])
                    if mappings and isinstance(mappings, list) and len(mappings) > 0:
                        net.mapping = mappings[0]
                    else:
                        net.mapping = {"net": name, "pin": channel}

                    net.type = NetType.ELoad
                    instrument_lower = item['instrument'].lower()
                    if 'rigol_dl' in instrument_lower or 'dl3' in instrument_lower:
                        net.device_type = 'rigol_dl3021'
                    elif 'pel30' in re.sub(r'[\s_-]', '', instrument_lower):
                        net.device_type = 'gwinstek_pel3000'
                    else:
                        raise RuntimeError(f'Unknown eload device type: {item["instrument"]}')

                    # Set channel and mux - for eloads, use the channel directly
                    net.channel = channel
                    net.mux = None  # ELoads don't use mux

                    net.setup_commands = []
                    net.teardown_function = None
                    net.setup_function = None
                    net.device = mapper_factory(net, net.device_type, item)
                    return net

                if role == NetType.Battery:
                    net = cls.__new__(cls)
                    net.name = name

                    # Get channel/pin from item
                    channel = _norm_pin(item)

                    # Set mapping to item's mappings if available, otherwise create a simple one
                    mappings = item.get("mappings", [])
                    if mappings and isinstance(mappings, list) and len(mappings) > 0:
                        net.mapping = mappings[0]
                    else:
                        net.mapping = {"net": name, "pin": channel}

                    net.type = NetType.Battery
                    instrument_lower = item['instrument'].lower()
                    if 'keithley' in instrument_lower:
                        net.device_type = 'keithley'
                    else:
                        raise RuntimeError(f'Unknown battery simulator device type: {item["instrument"]}')

                    # Set channel and mux - for battery simulators, use the channel directly
                    net.channel = channel
                    net.mux = None  # Battery simulators don't use mux

                    net.setup_commands = []
                    net.teardown_function = None
                    net.setup_function = None
                    net.device = mapper_factory(net, net.device_type, item)
                    return net

                if (os.environ.get("LAGER_HOSTLINK") == "1"
                        and role in (NetType.GPIO, NetType.ADC, NetType.DAC)):
                    # This container has no USB; the host agent drives these.
                    from ..hostlink.io_proxy import for_role
                    return for_role(item['role'], name, item)

                if (os.environ.get("LAGER_HOSTLINK") == "1"
                        and role in (NetType.Thermocouple, NetType.WattMeter,
                                     NetType.EnergyAnalyzer, NetType.Hsm,
                                     NetType.Rotation, NetType.Actuate, NetType.Arm,
                                     NetType.Webcam)):
                    # Same reason; the whole driver object lives in the agent.
                    from ..hostlink.net_proxy import open_net
                    return open_net(name, item['role'])

                if (os.environ.get("LAGER_HOSTLINK") == "1"
                        and role in (NetType.SPI, NetType.I2C)):
                    # Same reason: the dispatchers hand out host-side drivers.
                    from ..hostlink.bus_proxy import install
                    install()

                if role == NetType.GPIO:
                    # Check for instrument type - support MCC_USB-202, FT232H, or default to LabJack
                    instrument = item.get('instrument', '').lower()
                    if 'usb-202' in instrument or 'usb202' in instrument or 'mcc_usb-202' in instrument:
                        unique_id = item.get('unique_id') or item.get('address')
                        return USB202GPIO(name, _norm_pin(item), unique_id=unique_id)
                    elif 'ft232h' in instrument or 'ftdi' in instrument:
                        serial, pid, url = _ftdi_address_parts(item.get('address'))
                        return FT232HGPIO(
                            name, _norm_pin(item), serial=serial, pid=pid,
                            interface=(item.get('params') or {}).get('interface'),
                            url=url,
                        )
                    elif 'aardvark' in instrument or 'totalphase' in instrument:
                        params = item.get('params') or {}
                        port = int(params.get('port', 0))
                        target_power = bool(params.get('target_power', False))
                        serial = item.get('address') or None
                        return AardvarkGPIO(name, _norm_pin(item), port=port,
                                            serial=serial, target_power=target_power)
                    elif 'ykush3' in instrument:
                        return YKUSH3GPIO(name, _norm_pin(item), address=item.get('address'))
                    elif _UD_RE.search(instrument):
                        unique_id = item.get('unique_id') or item.get('address')
                        return LabJackUDGPIO(name, _norm_pin(item), unique_id=unique_id)
                    else:
                        # Default to LabJack for backward compatibility
                        return LabJackGPIO(name, _norm_pin(item))

                if role == NetType.ADC:
                    # Check for instrument type - support MCC_USB-202 or default to LabJack
                    instrument = item.get('instrument', '').lower()
                    if 'usb-202' in instrument or 'usb202' in instrument or 'mcc_usb-202' in instrument:
                        unique_id = item.get('unique_id') or item.get('address')
                        return USB202ADC(name, _norm_pin(item), unique_id=unique_id)
                    elif _UD_RE.search(instrument):
                        unique_id = item.get('unique_id') or item.get('address')
                        return LabJackUDADC(name, _norm_pin(item), unique_id=unique_id)
                    else:
                        # Default to LabJack for backward compatibility
                        return LabJackADC(name, _norm_pin(item))

                if role == NetType.DAC:
                    # Check for instrument type - support MCC_USB-202 or default to LabJack
                    instrument = item.get('instrument', '').lower()
                    if 'usb-202' in instrument or 'usb202' in instrument or 'mcc_usb-202' in instrument:
                        unique_id = item.get('unique_id') or item.get('address')
                        return USB202DAC(name, _norm_pin(item), unique_id=unique_id)
                    elif _UD_RE.search(instrument):
                        unique_id = item.get('unique_id') or item.get('address')
                        return LabJackUDDAC(name, _norm_pin(item), unique_id=unique_id)
                    else:
                        # Default to LabJack for backward compatibility
                        return LabJackDAC(name, _norm_pin(item))

                if role == NetType.Debug:
                    # use optional make_debug (pass net_info for device configuration)
                    return make_debug(name, item)

                if role == NetType.Thermocouple:
                    return PhidgetThermocouple(name, _norm_pin(item), _get_location(item))

                if role == NetType.DMM:
                    from ..measurement.dmm.dispatcher import make_net
                    return make_net(name, item)

                if role == NetType.BleSniffer:
                    from ..protocols.ble_sniffer.dispatcher import make_net
                    return make_net(name, item)

                if role == NetType.Solar:
                    from ..power.solar.solar_net_wrapper import SolarNetWrapper
                    return SolarNetWrapper(name, item)

                if role == NetType.Audio:
                    from ..automation.audio.audio_net_wrapper import AudioNetWrapper
                    return AudioNetWrapper(name, item)

                if role == NetType.Hsm:
                    from ..security.hsm.yubihsm2 import YubiHsm2
                    return YubiHsm2(name, item.get('address'))

                if role == NetType.WattMeter:
                    instrument = (item.get('instrument') or '').lower()
                    if 'joulescope' in instrument or 'js220' in instrument:
                        return JoulescopeJS220(name, _norm_pin(item), _get_location(item))
                    if 'ppk2' in instrument or 'ppk' in instrument or 'nordic' in instrument:
                        return PPK2Watt(name, _norm_pin(item), _get_location(item))
                    return YoctoWatt(name, _norm_pin(item), _get_location(item))

                if role == NetType.EnergyAnalyzer:
                    instrument = (item.get('instrument') or '').lower()
                    if 'joulescope' in instrument or 'js220' in instrument:
                        return JoulescopeEnergyAnalyzer(name, _norm_pin(item), _get_location(item))
                    if 'ppk2' in instrument or 'ppk' in instrument or 'nordic' in instrument:
                        return PPK2EnergyAnalyzer(name, _norm_pin(item), _get_location(item))
                    raise RuntimeError(f"Unsupported energy-analyzer instrument: {item.get('instrument')}")

                if role == NetType.Rotation:
                    return Rotation(name, _norm_pin(item), _get_location(item))

                if role == NetType.Wifi:
                    return Wifi(name, _norm_pin(item), _get_location(item))

                if role == NetType.Id:
                    # Built from the record alone: the net says where its UIDs
                    # are kept, and needs no instrument of its own.
                    from .id_net import IdNet
                    return IdNet(name, item)

                if role == NetType.Router:
                    address = item.get('address', '')
                    location = _get_location(item)
                    if isinstance(location, dict):
                        username = location.get('username', 'admin')
                        password = location.get('password', '')
                        use_ssl = location.get('use_ssl', False)
                    else:
                        username = item.get('username', 'admin')
                        password = item.get('password', '')
                        use_ssl = False
                    return MikroTikRouter(name, address, username, password, use_ssl=use_ssl)

                if role == NetType.Actuate:
                    return Actuate(name, _norm_pin(item), _get_location(item))

                if role == NetType.Arm:
                    port = item.get("port") or None
                    pin_val = _norm_pin(item)
                    return Dexarm(port=port, serial_number=Dexarm.serial_from_net_record(item),
                                  name=name, pin=pin_val)

                if role == NetType.UART:
                    return UARTNet(name, item)

                if role == NetType.Usb:
                    return USBNetWrapper(name, item)

                if role == NetType.Webcam:
                    return WebcamNetWrapper(name, item)

                if role == NetType.SPI:
                    return SPINet(name, item)

                if role == NetType.I2C:
                    return I2CNet(name, item)

                if role in (NetType.Analog, NetType.Logic):
                    # Handle scope/analog nets (e.g., Rigol oscilloscopes)
                    net = cls.__new__(cls)
                    net.name = name
                    channel = _norm_pin(item)
                    mappings = item.get("mappings", [])
                    if mappings and isinstance(mappings, list) and len(mappings) > 0:
                        net.mapping = mappings[0]
                    else:
                        net.mapping = {"net": name, "pin": channel}
                    net.type = role
                    instrument_lower = item['instrument'].lower()
                    if 'rigol' in instrument_lower or 'mso' in instrument_lower or 'ms0' in instrument_lower:
                        net.device_type = 'rigol_mso5000'
                    elif 'picoscope' in instrument_lower or 'pico' in instrument_lower:
                        # PicoScope handled via streaming daemon
                        net.device_type = 'picoscope_2000'
                    else:
                        raise RuntimeError(f'Unknown scope device type: {item["instrument"]}')
                    net.channel = channel
                    net.mux = None
                    net.setup_commands = []
                    net.teardown_function = None
                    net.setup_function = None
                    net.device = mapper_factory(net, net.device_type, item)
                    return net

        return None

    # ---------- typed factory ----------
    # One overload per NetType, so a type checker (and an editor) knows what
    # Net.get returns: the protocol in lager.nets.api that every instrument
    # family of the type provides. Runtime behavior is the def below.

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.PowerSupply], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.PowerSupplyNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Battery], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.BatteryNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.ELoad], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.ELoadNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Solar], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.SolarNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Analog], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.AnalogNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Logic], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.LogicNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.GPIO], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.GPIONet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.ADC], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.ADCNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.DAC], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.DACNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Debug], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.DebugNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.UART], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.UARTNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.SPI], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.SPINet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.I2C], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.I2CNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Usb], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.UsbNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Thermocouple], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.ThermocoupleNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.WattMeter], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.WattMeterNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.EnergyAnalyzer], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.EnergyAnalyzerNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.DMM], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.DMMNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.BleSniffer], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.BleSnifferNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Audio], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.AudioNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Id], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.IdNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Webcam], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.WebcamNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Hsm], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.HsmNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Rotation], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.RotationNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Wifi], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.WifiNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Router], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.RouterNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Actuate], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.ActuateNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: Literal[NetType.Arm], *,
            setup_function: Any = ..., teardown_function: Any = ...) -> api.ArmNet: ...

    @overload
    @classmethod
    def get(cls, name: str, type: NetType, *,
            setup_function: Any = ..., teardown_function: Any = ...) -> Any: ...
    @classmethod
    def get(cls, name: str, type: NetType, *, setup_function: Any = None,
            teardown_function: Any = None) -> Any:
        """The net called ``name`` of ``type``, ready to drive.

        What it returns depends on the type and the instrument behind the
        net; ``lager.nets.api`` has the protocol each type provides. A name
        the box does not have raises ``InvalidNetError``, except on lookup
        paths that return ``None`` instead (code that probes for a net relies
        on that), so a script that may name a missing net checks for both.
        """
        net = cls._get_unguarded(name, type, setup_function=setup_function,
                                 teardown_function=teardown_function)
        # Under a bench policy, nets driven in this process check it before
        # each change (advisory; see lager.nets.policy_guard).
        from .policy_guard import guard_net
        return guard_net(name, type, net)

    @staticmethod
    def metadata(name: str) -> "NetMetadata":
        """How the net called ``name`` is wired, and the safety limits the box
        enforces on it. Same as ``lager.bench.net(name)``.

        A read of the box's description, not of the instrument: it works for a
        net whatever its type, and needs no ``Net.get`` first.
        """
        from ..bench import net as _bench_net
        return _bench_net(name)

    @classmethod
    def _get_unguarded(cls, name, type, *, setup_function=None, teardown_function=None):
        if type == NetType.Waveform:
            # Kept in the enum so a script that names it still imports, but no
            # driver backs it: without this the lookup fell through to the
            # scope mapper and failed with "Invalid mapper type rigol_mso5000".
            raise NotImplementedError(
                "NetType.Waveform has no driver yet, so Net.get() cannot return "
                "one. To read a signal on an oscilloscope channel, use "
                "NetType.Analog.")
        local_net = cls.get_from_saved_json(name, type)
        if local_net:
            return local_net

        muxes = cls.get_local_nets()
        if not muxes:
            try:
                muxes = json.loads(os.getenv("LAGER_MUXES", "[]"))
            except Exception:
                muxes = []

        if type is None or type in (
            NetType.GPIO,
            NetType.ADC,
            NetType.DAC,
            NetType.Thermocouple,
            NetType.WattMeter,
            NetType.EnergyAnalyzer,
            NetType.Rotation,
            NetType.Wifi,
            NetType.Router,
            NetType.Actuate,
            NetType.Debug,
            NetType.Analog,
            NetType.Logic,
            NetType.UART,
            NetType.Usb,
        ):
            for mux in muxes:
                # Skip nets with unknown roles (e.g., webcam) that aren't in NetType enum
                try:
                    mux_role = NetType.from_role(mux["role"])
                except KeyError:
                    continue
                for mapping in mux.get("mappings", []):
                    if mapping.get("net") == name and (type is None or type == mux_role):
                        _, pin = mux["scope_points"][0]

                        if mux_role == NetType.GPIO:
                            try:
                                norm_pin = int(pin)
                            except Exception:
                                norm_pin = pin
                            # Check for instrument type - support MCC_USB-202, FT232H, or default to LabJack
                            instrument = mapping.get('instrument', '').lower()
                            if 'usb-202' in instrument or 'usb202' in instrument or 'mcc_usb-202' in instrument:
                                unique_id = mapping.get('unique_id') or mapping.get('device_override')
                                return USB202GPIO(name, norm_pin, unique_id=unique_id)
                            elif 'ft232h' in instrument or 'ftdi' in instrument:
                                serial, pid, url = _ftdi_address_parts(
                                    mapping.get('device_override'))
                                return FT232HGPIO(
                                    name, norm_pin, serial=serial, pid=pid,
                                    interface=(mapping.get('params') or {}).get(
                                        'interface'),
                                    url=url,
                                )
                            elif 'aardvark' in instrument or 'totalphase' in instrument:
                                params = mapping.get('params') or {}
                                port = int(params.get('port', 0))
                                target_power = bool(params.get('target_power', False))
                                serial = mapping.get('device_override') or None
                                return AardvarkGPIO(name, norm_pin, port=port,
                                                    serial=serial, target_power=target_power)
                            elif 'ykush3' in instrument:
                                return YKUSH3GPIO(name, norm_pin,
                                                  address=mapping.get('device_override'))
                            elif _UD_RE.search(instrument):
                                unique_id = mapping.get('unique_id') or mapping.get('device_override')
                                return LabJackUDGPIO(name, norm_pin, unique_id=unique_id)
                            else:
                                return LabJackGPIO(name, norm_pin)

                        if mux_role == NetType.ADC:
                            try:
                                norm_pin = int(pin)
                            except Exception:
                                norm_pin = pin
                            # Check for instrument type - support MCC_USB-202 or default to LabJack
                            instrument = mapping.get('instrument', '').lower()
                            if 'usb-202' in instrument or 'usb202' in instrument or 'mcc_usb-202' in instrument:
                                unique_id = mapping.get('unique_id') or mapping.get('device_override')
                                return USB202ADC(name, norm_pin, unique_id=unique_id)
                            elif _UD_RE.search(instrument):
                                unique_id = mapping.get('unique_id') or mapping.get('device_override')
                                return LabJackUDADC(name, norm_pin, unique_id=unique_id)
                            else:
                                return LabJackADC(name, norm_pin)

                        if mux_role == NetType.DAC:
                            try:
                                norm_pin = int(pin)
                            except Exception:
                                norm_pin = pin
                            # Check for instrument type - support MCC_USB-202 or default to LabJack
                            instrument = mapping.get('instrument', '').lower()
                            if 'usb-202' in instrument or 'usb202' in instrument or 'mcc_usb-202' in instrument:
                                unique_id = mapping.get('unique_id') or mapping.get('device_override')
                                return USB202DAC(name, norm_pin, unique_id=unique_id)
                            elif _UD_RE.search(instrument):
                                unique_id = mapping.get('unique_id') or mapping.get('device_override')
                                return LabJackUDDAC(name, norm_pin, unique_id=unique_id)
                            else:
                                return LabJackDAC(name, norm_pin)

                        if mux_role == NetType.Debug:
                            return make_debug(name, mapping)

                        if mux_role == NetType.Thermocouple:
                            return PhidgetThermocouple(name, int(pin), mapping["location"])
                        if mux_role == NetType.WattMeter:
                            instrument = (mapping.get('instrument') or '').lower()
                            if 'joulescope' in instrument or 'js220' in instrument:
                                return JoulescopeJS220(name, int(pin), mapping.get("location"))
                            if 'ppk2' in instrument or 'ppk' in instrument or 'nordic' in instrument:
                                return PPK2Watt(name, int(pin), mapping.get("location"))
                            return YoctoWatt(name, int(pin), mapping.get("location"))
                        if mux_role == NetType.EnergyAnalyzer:
                            instrument = (mapping.get('instrument') or '').lower()
                            if 'joulescope' in instrument or 'js220' in instrument:
                                return JoulescopeEnergyAnalyzer(name, int(pin), mapping.get("location"))
                            if 'ppk2' in instrument or 'ppk' in instrument or 'nordic' in instrument:
                                return PPK2EnergyAnalyzer(name, int(pin), mapping.get("location"))
                            raise RuntimeError(f"Unsupported energy-analyzer instrument: {mapping.get('instrument')}")
                        if mux_role == NetType.Rotation:
                            return Rotation(name, int(pin), mapping.get("location"))
                        if mux_role == NetType.Wifi:
                            return Wifi(name, int(pin), mapping.get("location"))
                        if mux_role == NetType.Actuate:
                            return Actuate(name, int(pin), mapping.get("location"))
                        if mux_role == NetType.Arm:
                            port = mapping.get("port") or None
                            try:
                                pin_val = int(pin)
                            except Exception:
                                pin_val = pin
                            return Dexarm(port=port, serial_number=Dexarm.serial_from_net_record(mapping),
                                          name=name, pin=pin_val)

                        if mux_role == NetType.UART:
                            return UARTNet(name, mux)

                        if mux_role == NetType.Usb:
                            return USBNetWrapper(name, mux)

                        if mux_role == NetType.Webcam:
                            return WebcamNetWrapper(name, mux)

        return cls(
            name,
            type,
            muxes,
            setup_function=setup_function,
            teardown_function=teardown_function,
        )

    # ---------- instance ----------

    def __init__(self, name, type, muxes, *, setup_function=None, teardown_function=None):
        if type is not None and not isinstance(type, NetType):
            raise TypeError("Net type must be NetType enum")

        self.name = name
        self.mapping = None
        self.setup_commands = []
        self.teardown_function = teardown_function

        for mux in muxes:
            # Skip nets with unknown roles (e.g., webcam) that aren't in NetType enum
            try:
                mux_role = NetType.from_role(mux["role"])
            except KeyError:
                continue
            for mapping in mux.get("mappings", []):
                if mapping.get("net") == name and (type is None or type == mux_role):
                    _, letter = mux["scope_points"][0]
                    self.type = mux_role
                    self.device_type = mapping.get("device_override", mux_role.device_type)
                    self.mapping = mapping
                    self.mux = Mux(letter)
                    self.channel = channel_name_to_number(letter)

        if self.mapping is None:
            raise InvalidNetError(name)

        if self.needs_mux and setup_function is None:
            raise SetupFunctionRequiredError(name, self.type)
        self.setup_function = setup_function
        self.device = mapper_factory(self, self.device_type, self.mapping)

    def __str__(self):
        return f'<Net name="{self.name}" type={self.type} device_type={self.device_type}>'

    @property
    def needs_mux(self):
        return self.type in (NetType.Analog,)

    @property
    def location(self):
        parts = self.mapping["location"].strip().split(",")
        if len(parts) != 3:
            raise ValueError(f"Invalid location parts: {parts}")
        return [float(parts[0].strip()), float(parts[1].strip()), float(parts[2].strip())]

    # ---------- enable/disable ----------

    def enable(self):
        if self.setup_function:
            self.setup_function(self, self.device)
        if self.type == NetType.Analog:
            if self.mux:
                self.mux.connect(self)
            self.device.enable_channel(self.channel)

        if self.type == NetType.Logic:
            if not self.device.is_la_enabled():
                self.device.enable_la()
            self.device.enable_la_channel(self.channel)
            self.device.set_la_active_channel(self.channel)

        if self.type == NetType.Battery:
            self.device.enable_sim_output()

        if self.type == NetType.PowerSupply:
            if self.device_type in ("keithley", "keithley_2", "keithley_3"):
                self.device.enable()
                self.device.init_continuous()
            else:
                self.device.enable_output(self.channel)

        if self.type == NetType.ELoad:
            self.device.enable()

        if self.type == NetType.PowerSupply2Q:
            self.device.enable_output()

    def disable(self, teardown=True):
        if teardown and self.teardown_function:
            self.teardown_function(self, self.device)

        if self.type == NetType.Analog:
            if self.mux:
                self.mux.clear()
            self.device.disable_channel(self.channel)

        if self.type == NetType.Logic:
            self.device.disable_la_channel(self.channel)
            for i in range(0, 16):
                if self.device.is_la_channel_enabled(i):
                    return
            self.device.disable_la()

        if self.type == NetType.Battery:
            self.device.disable_sim_output()

        if self.type == NetType.PowerSupply:
            if self.device_type in ("keithley", "keithley_2", "keithley_3"):
                self.device.disable()
            else:
                self.device.disable_output(self.channel)

        if self.type == NetType.ELoad:
            self.device.disable()

        if self.type == NetType.PowerSupply2Q:
            self.device.disable_output()

    def __getattr__(self, attr):
        return getattr(self.device, attr)


# ----------------------------- example hooks -----------------------------

def setup_vbus(net, device):
    # placeholder for device-specific analog scope setup
    pass


def teardown_vbus(net, device):
    # placeholder for device-specific analog scope teardown
    pass

