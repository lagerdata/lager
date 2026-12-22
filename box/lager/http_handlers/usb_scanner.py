# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""USB instrument scanner for the Lager Box HTTP server.

Originally extracted from cli/impl/query_instruments.py so the scan logic
could be imported by HTTP handlers deployed inside the box container. That
CLI-side copy was deleted in the :9000 migration, so this module is now the
only copy -- see the note above ``custom_instruments`` below. There is no
CLI-side scan fallback: ``lager nets add``, ``add-all``, ``instruments`` and
the net TUI all read the tables here through GET :9000/instruments/list,
which is why narrowing a channel list here closes every one of them at once.
"""

import glob
import logging
import os
import re
import signal
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Optional, TypeVar

logger = logging.getLogger(__name__)

try:
    # Custom-device framework (manual cable-to-instrument assignments). Guarded
    # so a partial deployment without lager.devices degrades to "no custom
    # devices" instead of taking the scanner down — same philosophy as the
    # box_http_server route-import guards.
    from lager.devices import catalog as _catalog
    from lager.devices import custom_store as _custom_store
    from lager.devices import serial_id as _serial_id
    from lager.devices import video_id as _video_id
    from lager.automation.audio import audio_id as _audio_id
except Exception:
    _catalog = _custom_store = _serial_id = _video_id = _audio_id = None

T = TypeVar('T')


# ---------------------------------------------------------------------------
#  Timeout helper
# ---------------------------------------------------------------------------

class _ScanTimeoutError(Exception):
    pass


def _timeout_handler(signum, frame):
    raise _ScanTimeoutError("Operation timed out")


def with_timeout(seconds: int, default: T = None) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator that aborts a function after *seconds* and returns *default*."""
    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        def wrapper(*args, **kwargs) -> T:
            # signal.signal() only works on the main thread. When this runs
            # inside a ThreadingHTTPServer worker (e.g. /instruments/list),
            # fall back to running without a signal-based timeout.
            if threading.current_thread() is not threading.main_thread():
                return func(*args, **kwargs)
            old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
            signal.alarm(seconds)
            try:
                result = func(*args, **kwargs)
                signal.alarm(0)
                return result
            except _ScanTimeoutError:
                return default
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_handler)
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
#  Static USB table (the only copy; see the module docstring)
# ---------------------------------------------------------------------------

SUPPORTED_USB: Dict[str, Dict] = {
    # supply
    "Rigol_DP811":       {"vid": "1ab1", "pid": "0e11", "net_type": ["power-supply"]},
    "Rigol_DP821":       {"vid": "1ab1", "pid": "0e11", "net_type": ["power-supply"]},
    "Rigol_DP831":       {"vid": "1ab1", "pid": "0e31", "net_type": ["power-supply"]},
    "Rigol_DP832":       {"vid": "1ab1", "pid": "0e11", "net_type": ["power-supply"]},
    "EA_PSB_10080_60":   {"vid": "232e", "pid": "0053", "net_type": ["power-supply", "solar"]},
    "EA_PSB_10060_60":   {"vid": "232e", "pid": "0053", "net_type": ["power-supply", "solar"]},
    "KEYSIGHT_E36233A":  {"vid": "2a8d", "pid": "3302", "net_type": ["power-supply"]},
    "KEYSIGHT_E36313A":  {"vid": "2a8d", "pid": "1202", "net_type": ["power-supply"]},
    "KEYSIGHT_E36312A":  {"vid": "2a8d", "pid": "1102", "net_type": ["power-supply"]},
    # f4ec:1410 is the whole SPD1000X series (iProduct "SPD1000X"), so an
    # SPD1305X lands here too; the driver reads the model from *IDN?.
    "Siglent_SPD1168X":  {"vid": "f4ec", "pid": "1410", "net_type": ["power-supply"]},
    # battery
    "Keithley_2281S":    {"vid": "05e6", "pid": "2281", "net_type": ["battery", "power-supply"]},
    # scope
    "Rigol_MSO5204":     {"vid": "1ab1", "pid": "0515", "net_type": ["scope", "scope-channel", "logic"]},
    # DS1000Z series: DS1054Z, DS1074Z, DS1104Z and their Plus versions. The
    # scope daemon reads the model from *IDN? and drives it over SCPI alone.
    "Rigol_DS1000Z":     {"vid": "1ab1", "pid": "04ce", "net_type": ["scope", "scope-channel"]},
    # Pico Technology ships a different product id for nearly every PicoScope
    # model across the 2000/3000/4000/5000 series, and reuses none of them, so
    # a per-PID allow-list here means a scope Lager supports goes undetected
    # until someone adds a line. Matched by vendor id instead (see
    # _VID_ONLY_VENDORS), the same way the SEGGER J-Link and Plugable hub udev
    # rules and the vendor-wide 0ce9 rule in 99-instrument.rules already work.
    # The pid below is the 2204A/2205A, kept so the model name resolves for the
    # unit we test against; anything else 0ce9 lands on the generic entry.
    "Picoscope_2000":    {"vid": "0ce9", "pid": "1007", "net_type": ["scope", "scope-channel"]},
    "Picoscope":         {"vid": "0ce9", "pid": None,   "net_type": ["scope", "scope-channel"]},
    # adc / gpio / dac / spi / i2c
    "LabJack_T7":        {"vid": "0cd5", "pid": "0007", "net_type": ["gpio", "adc", "dac", "spi", "i2c"]},
    # U3-HV and U3-LV share this product id -- the scanner cannot tell them
    # apart, so the entry is the family. The driver reads the variant from
    # the device (u3.U3.isHV) when it opens; the scanner cannot, so
    # CHANNEL_MAPS below treats every U3 as an HV and leaves FIO0-FIO3 out of
    # the gpio channels. See the comment there for why that is not a setting.
    # spi/i2c are U3 firmware commands (0xF8/0x3A and 0xF8/0x3B), not LJM
    # registers, and are driven through LabJackPython over the Exodriver. They
    # need U3 hardware 1.21 or greater; every U3 we have is well past that.
    "LabJack_U3":        {"vid": "0cd5", "pid": "0003", "net_type": ["gpio", "adc", "dac", "spi", "i2c"]},
    "Aardvark":          {"vid": "0403", "pid": "e0d0", "net_type": ["spi", "i2c", "gpio"]},
    # FT232H — single channel. The chip can run in MPSSE mode (SPI / I2C /
    # GPIO / JTAG-SWD via libftdi) OR in async-serial mode (UART via
    # ``ftdi_sio`` → ``/dev/ttyUSB0``), but not both simultaneously. We
    # advertise every role so a single FT232H can host any one of them; the
    # user is responsible for not mixing MPSSE and UART roles on the same
    # chip.
    "FTDI_FT232H":       {"vid": "0403", "pid": "6014", "net_type": ["spi", "i2c", "gpio", "debug", "uart"]},
    # FT2232H — two MPSSE channels (A and B). The most common FTDI variant
    # used for ARM debugging (Olimex, generic JTAG cables); channel A is
    # typically wired to JTAG/SWD and channel B is free for SPI/I2C/GPIO or
    # UART. We advertise every role here so a single chip can host one debug
    # net (channel A) plus a UART net (channel B) at the same time.
    "FTDI_FT2232H":      {"vid": "0403", "pid": "6010", "net_type": ["spi", "i2c", "gpio", "debug", "uart"]},
    "MCC_USB-202":       {"vid": "09db", "pid": "012b", "net_type": ["adc", "dac", "gpio"]},
    # debug — J-Link family (handled by the J-Link backend)
    "J-Link":            {"vid": "1366", "pid": "1024", "net_type": ["debug"]},
    "J-Link_Plus":       {"vid": "1366", "pid": "0101", "net_type": ["debug"]},
    "J-Link_Base_Compact": {"vid": "1366", "pid": "1020", "net_type": ["debug"]},
    "Flasher_ARM":       {"vid": "1366", "pid": "0503", "net_type": ["debug"]},
    "J-Link_Flasher_Pro": {"vid": "1366", "pid": "0105", "net_type": ["debug"]},
    # On-board J-Link OB (dev-kit probes): 0x1015 is one VCOM + MSD, 0x1051 is
    # two VCOMs + MSD. Any other SEGGER PID falls back to "J-Link" (see
    # _VID_FALLBACK_NAME below).
    "J-Link_OB":         {"vid": "1366", "pid": "1015", "net_type": ["debug"]},
    "J-Link_OB_2VCOM":   {"vid": "1366", "pid": "1051", "net_type": ["debug"]},
    # debug — OpenOCD-backed probes (ST-Link, CMSIS-DAP, FTDI)
    # ST-Link v2 / v2-1 / v3 share a single OpenOCD interface/stlink.cfg.
    "STLink_v2":         {"vid": "0483", "pid": "3748", "net_type": ["debug"]},
    "STLink_v2_1":       {"vid": "0483", "pid": "374b", "net_type": ["debug"]},
    "STLink_v3_Mini":    {"vid": "0483", "pid": "374d", "net_type": ["debug"]},
    "STLink_v3":         {"vid": "0483", "pid": "374e", "net_type": ["debug"]},
    "STLink_v3_2VCP":    {"vid": "0483", "pid": "374f", "net_type": ["debug"]},
    # Raspberry Pi Picoprobe (CMSIS-DAP firmware on an RP2040).
    "RP2040_Picoprobe":  {"vid": "2e8a", "pid": "000c", "net_type": ["debug"]},
    # Atmel EDBG (CMSIS-DAP) — common on SAMD dev boards.
    "Atmel_EDBG":        {"vid": "03eb", "pid": "2111", "net_type": ["debug"]},
    # NXP / ARM DAPLink-style CMSIS-DAP adapters.
    "DAPLink":           {"vid": "0d28", "pid": "0204", "net_type": ["debug"]},
    # Generic FTDI-chip debug cables share PIDs with the general-purpose FTDI
    # chips above, so those entries carry the debug net_type instead of a
    # duplicate. Olimex probes have their own VID, one PID per model; each
    # maps to its stock OpenOCD cfg (``_OLIMEX_PID_TO_CFG`` in debug/openocd.py).
    "Olimex_ARM-USB-OCD-H":  {"vid": "15ba", "pid": "002b", "net_type": ["debug"]},
    "Olimex_ARM-USB-TINY-H": {"vid": "15ba", "pid": "002a", "net_type": ["debug"]},
    "Olimex_ARM-USB-OCD":    {"vid": "15ba", "pid": "0003", "net_type": ["debug"]},
    "Olimex_ARM-USB-TINY":   {"vid": "15ba", "pid": "0004", "net_type": ["debug"]},
    # usb
    "Acroname_8Port":    {"vid": "24ff", "pid": "0013", "net_type": ["usb"]},
    "Acroname_4Port":    {"vid": "24ff", "pid": "0011", "net_type": ["usb"]},
    "YKUSH_Hub":         {"vid": "04d8", "pid": "f2f7", "net_type": ["usb"]},
    # Three switchable USB ports and three GPIO pins. Its switchable 5V output
    # is deliberately not a net: it can only switch on and off, so most of a
    # power-supply net's controls would not apply.
    "YKUSH3_Hub":        {"vid": "04d8", "pid": "f11b", "net_type": ["usb", "gpio"]},
    # 0x2230 is Plugable's OWN vendor ID; 0x5411 tracks the Realtek RTS5411
    # hub silicon Plugable reuses across its dock line, so this entry matches
    # any Plugable RTS5411 hub. Validated on a UD-CAM.
    "Plugable_USB_Hub":  {"vid": "2230", "pid": "5411", "net_type": ["usb"]},
    # eload
    "Rigol_DL3021":      {"vid": "1ab1", "pid": "0e11", "net_type": ["eload"]},
    # The whole PEL-3000 / PEL-3000E series shares 2184:000d. It is a USB CDC
    # ACM port, not USB-TMC; the driver finds its ttyACM from the serial.
    "GWInstek_PEL3000":  {"vid": "2184", "pid": "000d", "net_type": ["eload"]},
    # dmm. PID 0x1203 is from a plain SDM3065X. Older Siglent firmware
    # enumerates as 0xee38, which is shared with other Siglent instruments and
    # so is not matched here. The driver checks *IDN? on open either way.
    "Siglent_SDM3065X":  {"vid": "f4ec", "pid": "1203", "net_type": ["dmm"]},
    # camera — ``_by_camera`` below detects any USB video class camera, so an
    # entry here is only needed to give a model its own name; the rest are
    # listed as ``GENERIC_WEBCAM_NAME``.
    # A camera's microphone is a USB audio interface on the same device, so every
    # camera may take an ``audio`` net. ``_by_camera`` advertises it only while
    # the box has a sound card for the device that can record.
    "Logitech_BRIO_HD":  {"vid": "046d", "pid": "085e", "net_type": ["webcam", "audio"]},
    "Logitech_BRIO":     {"vid": "046d", "pid": "0856", "net_type": ["webcam", "audio"]},
    "Logitech_BRIO_4K_Stream": {"vid": "046d", "pid": "086b", "net_type": ["webcam", "audio"]},
    "Logitech_4K_Pro":   {"vid": "046d", "pid": "087f", "net_type": ["webcam", "audio"]},
    "Logitech_C930e":    {"vid": "046d", "pid": "0843", "net_type": ["webcam", "audio"]},
    "Logitech_C925e":    {"vid": "046d", "pid": "085b", "net_type": ["webcam", "audio"]},
    "Logitech_C922_Pro": {"vid": "046d", "pid": "085c", "net_type": ["webcam", "audio"]},
    "Logitech_C920":     {"vid": "046d", "pid": "082d", "net_type": ["webcam", "audio"]},
    "Logitech_C615":     {"vid": "046d", "pid": "082c", "net_type": ["webcam", "audio"]},
    "Logitech_C270":     {"vid": "046d", "pid": "0825", "net_type": ["webcam", "audio"]},
    "Logitech_StreamCam": {"vid": "046d", "pid": "0893", "net_type": ["webcam", "audio"]},
    # ELP global-shutter camera (AR0234 sensor), USB 2.0 UVC. Its serial is a
    # fixed firmware string, 01.00.00, so two on one box are addressed by port.
    "ELP_Global_Shutter_AR0234": {"vid": "32e4", "pid": "0234", "net_type": ["webcam", "audio"]},
    # IPEVO V4K PRO document camera, USB 2.0 UVC with a microphone whose
    # response ends near 8 kHz. It reports no serial, so it is addressed by port.
    "IPEVO_V4K_PRO":     {"vid": "1778", "pid": "d00e", "net_type": ["webcam", "audio"]},
    # watt-meter
    "Yocto_Watt":        {"vid": "24e0", "pid": "002a", "net_type": ["watt-meter"]},
    "Joulescope_JS220":  {"vid": "16d0", "pid": "10ba", "net_type": ["watt-meter", "energy-analyzer"]},
    "Nordic_PPK2":       {"vid": "1915", "pid": "c00a", "net_type": ["watt-meter", "energy-analyzer"]},
    # ble-sniffer: a Nordic board running the nRF Sniffer for Bluetooth LE
    # firmware (nRF52840 Dongle), USB CDC ACM. The firmware is flashed outside
    # Lager; see docs/source/supported-instruments.
    "Nordic_nRF_Sniffer": {"vid": "1915", "pid": "522a", "net_type": ["ble-sniffer"]},
    # thermocouple
    "Phidget":           {"vid": "06c2", "pid": "0046", "net_type": ["thermocouple"]},
    # hsm
    "YubiHSM_2":         {"vid": "1050", "pid": "0030", "net_type": ["hsm"]},
    # uart
    "Prolific_USB_Serial": {"vid": "067b", "pid": "23a3", "net_type": ["uart"]},
    "SiLabs_CP210x":     {"vid": "10c4", "pid": "ea60", "net_type": ["uart"]},
    "FTDI_FT232R":       {"vid": "0403", "pid": "6001", "net_type": ["uart"]},
    # FT4232H — four channels (A/B/C/D). A and B can run MPSSE (JTAG/SWD),
    # so we advertise ``debug`` alongside ``uart``. C and D are UART-only.
    # The OpenOCD backend reads the FTDI channel index out of the debug net's
    # ``device`` field (``STM32F4x@A``) or its ``probe_channel`` field.
    #
    # ``spi``/``i2c``/``gpio`` are advertised too, now that the drivers can
    # address the part and the channel (``params.interface``). Which channel
    # each is legal on is NOT uniform and is enforced per net at driver
    # construction, not here: I2C and SPI need MPSSE and so are limited to A
    # and B, while GPIO uses asynchronous bitbang and works on all four.
    # See ``lager.util.ftdi_url.validate_interface``.
    "FTDI_FT4232H":      {"vid": "0403", "pid": "6011", "net_type": ["uart", "debug", "spi", "i2c", "gpio"]},
    "ESP32_JTAG_Serial": {"vid": "303a", "pid": "1001", "net_type": ["uart"]},
}

CHANNEL_MAPS: Dict[str, Dict[str, List[str]]] = {
    "Rigol_DP811":            {"power-supply": ["1"]},
    "Rigol_DP821":            {"power-supply": ["1", "2"]},
    "Rigol_DP831":            {"power-supply": ["1", "2", "3"]},
    "Rigol_DP832":            {"power-supply": ["1", "2", "3"]},
    "EA_PSB_10080_60":        {"power-supply": ["1"], "solar": ["1"]},
    "EA_PSB_10060_60":        {"power-supply": ["1"], "solar": ["1"]},
    "KEYSIGHT_E36233A":       {"power-supply": ["1", "2"]},
    "KEYSIGHT_E36313A":       {"power-supply": ["1", "2", "3"]},
    "KEYSIGHT_E36312A":       {"power-supply": ["1", "2", "3"]},
    "Siglent_SPD1168X":       {"power-supply": ["1"]},
    "Keithley_2281S":         {"power-supply": ["1"], "battery": ["1"]},
    # Channel lists are the conservative two-channel default; the real count
    # is filled in at scan time from the scope daemon's detected model
    # (_pico_daemon_capabilities), because it varies from 2 to 4 within every
    # series and the USB descriptors do not say which.
    "Picoscope_2000":         {"scope": [], "scope-channel": ["1", "2"]},
    "Picoscope":              {"scope": [], "scope-channel": ["1", "2"]},
    "Rigol_MSO5204":          {"scope": [], "scope-channel": ["1", "2", "3", "4"],
                           "logic": ["1"]},
    "Rigol_DS1000Z":          {"scope": [], "scope-channel": ["1", "2", "3", "4"]},
    "LabJack_T7": {
        "gpio": [
            "CIO0", "CIO1", "CIO2", "CIO3",
            "EIO0", "EIO1", "EIO2", "EIO3", "EIO4", "EIO5", "EIO6", "EIO7",
            "MIO0", "MIO1", "MIO2",
            "FIO0", "FIO1", "FIO2", "FIO3", "FIO4", "FIO5", "FIO6", "FIO7",
        ],
        "adc": [
            "AIN0", "AIN1", "AIN2", "AIN3", "AIN4", "AIN5", "AIN6", "AIN7",
            "AIN8", "AIN9", "AIN10", "AIN11", "AIN12", "AIN13",
        ],
        "dac": ["DAC0", "DAC1"],
        "spi": ["FIO0-FIO3"],
        "i2c": ["FIO4-FIO5"],
    },
    # A U3's AIN and DIO numbers name the SAME physical pins: AIN4-AIN7 are
    # FIO4-FIO7 and AIN8-AIN15 are EIO0-EIO7, in analog rather than digital
    # mode. Both are listed because either is a valid choice; the driver sets
    # the mode when the net is used.
    #
    # FIO0-FIO3 are absent from "gpio" on purpose: the whole family is treated
    # as a U3-HV, where those four are the fixed high-voltage analog inputs and
    # no mask bit will ever make them digital. This table is built from a USB
    # descriptor and a U3-LV reports the same product id, so the scanner has
    # nothing to ask -- only an open handle knows (u3.U3.isHV), and by then the
    # net exists. Of the two ways to be wrong, advertising a pin that cannot
    # work is the worse one: the net is created happily and then fails at first
    # use, on hardware, in the middle of a run. Omitting it costs a U3-LV owner
    # four digital lines; AIN0-AIN3 and the other sixteen DIO are unaffected.
    #
    # Not configurable on purpose. An env var or a --force flag is a knob whose
    # only correct setting depends on the variant we cannot detect, so it moves
    # the guess to the user without handing them anything to decide it with.
    # The driver still reads isHV and still rejects a bad pin at use time
    # (box/lager/io/labjack_ud_handle.py), which is what catches a net created
    # before this change or written straight to the box.
    "LabJack_U3": {
        "gpio": [
            "FIO4", "FIO5", "FIO6", "FIO7",
            "EIO0", "EIO1", "EIO2", "EIO3", "EIO4", "EIO5", "EIO6", "EIO7",
            "CIO0", "CIO1", "CIO2", "CIO3",
        ],
        "adc": [
            "AIN0", "AIN1", "AIN2", "AIN3", "AIN4", "AIN5", "AIN6", "AIN7",
            "AIN8", "AIN9", "AIN10", "AIN11", "AIN12", "AIN13", "AIN14",
            "AIN15",
        ],
        "dac": ["DAC0", "DAC1"],
        # LabJackPython's own defaults, and what LabJack's U3 wiring diagrams
        # show: SPI is CS=FIO4, CLK=FIO5, MISO=FIO6, MOSI=FIO7; I2C is
        # SDA=FIO6, SCL=FIO7. Note the SPI span runs CS/CLK/MISO/MOSI -- MISO
        # before MOSI, the opposite of the T7 span above. That is the vendor's
        # ordering, not a typo here.
        #
        # The two spans OVERLAP, which the T7's do not. On a U3-HV every usable
        # FIO sits inside FIO4-FIO7, so there is nowhere disjoint to put them
        # that does not require the DB15 for EIO/CIO -- and advertising a
        # channel that needs a breakout the scanner cannot know is attached is
        # the same mistake as advertising FIO0-FIO3. One net of each is fine;
        # the pin conflict tracker warns if a single script drives both.
        "spi": ["FIO4-FIO7"],
        "i2c": ["FIO6-FIO7"],
    },
    "MCC_USB-202": {
        "adc": ["CH0", "CH1", "CH2", "CH3", "CH4", "CH5", "CH6", "CH7"],
        "dac": ["DAC0", "DAC1"],
        "gpio": ["DIO0", "DIO1", "DIO2", "DIO3", "DIO4", "DIO5", "DIO6", "DIO7"],
    },
    "Aardvark": {
        "spi": ["SPI0"],
        "i2c": ["I2C0"],
        "gpio": ["SCL", "SDA", "MISO", "SCK", "MOSI", "SS"],
    },
    "FTDI_FT232H": {
        "spi": ["SPI0"],
        "i2c": ["I2C0"],
        # ADBUS only. The ACBUS (8-15) exists on this part, but the GPIO
        # driver's GpioAsyncController is 8 bits wide and cannot drive it,
        # so offering 8-15 created nets that failed at first use.
        "gpio": ["4", "5", "6", "7"],
        "debug": ["DEVICE_TYPE"],
        # UART channels are filled in at scan time from the actual tty
        # device path (``/dev/ttyUSB<N>``); the scanner replaces this list
        # when it enumerates the chip's tty. Empty default keeps the role
        # registered without claiming a specific path.
        "uart": [],
    },
    "FTDI_FT2232H": {
        "spi": ["SPI0"],
        "i2c": ["I2C0"],
        "gpio": ["4", "5", "6", "7"],  # ADBUS only; see FTDI_FT232H
        # Multi-channel: DEVICE_TYPE@A and DEVICE_TYPE@B are both placeholders
        # that the CLI/TUI prompts replace with a real MCU name; the suffix
        # tells the OpenOCD backend which interface to bind to.
        "debug": ["DEVICE_TYPE@A", "DEVICE_TYPE@B"],
        # UART tty paths are populated at scan time (same as FT232H); empty
        # default avoids handing the TUI raw interface indices like ``0``
        # that would later land in the saved net's ``pin`` field and break
        # the UART dispatcher's serial lookup.
        "uart": [],
    },
    "FTDI_FT4232H": {
        # A and B can drive JTAG/SWD via OpenOCD's ftdi driver; C/D cannot.
        "debug": ["DEVICE_TYPE@A", "DEVICE_TYPE@B"],
        # See FT2232H note above — placeholder list is filled with real
        # ``/dev/ttyUSB*`` paths by the scanner; if enumeration fails the
        # role is dropped entirely rather than advertised as a bare index.
        "uart": [],
        # MPSSE-only, so A and B just like ``debug``. Which channel a net
        # lands on is ``params.interface``; the driver refuses C/D for these
        # two roles (``ftdi_url.validate_interface(require_mpsse=True)``).
        "spi": ["SPI0"],
        "i2c": ["I2C0"],
        # 0-7, not the FT2232H's 4-7. The FT4232H has no ACBUS, so bits 8-15
        # do not exist. And its GPIO runs as asynchronous bitbang rather than
        # MPSSE, so AD0-AD3 are not reserved for clock/data the way the sibling entry assumes —
        # which is what makes C and D usable as GPIO despite having no MPSSE.
        "gpio": ["0", "1", "2", "3", "4", "5", "6", "7"],
    },
    "J-Link":                 {"debug": ["DEVICE_TYPE"]},
    "J-Link_Plus":            {"debug": ["DEVICE_TYPE"]},
    "J-Link_Base_Compact":    {"debug": ["DEVICE_TYPE"]},
    "Flasher_ARM":            {"debug": ["DEVICE_TYPE"]},
    "J-Link_Flasher_Pro":     {"debug": ["DEVICE_TYPE"]},
    "J-Link_OB":              {"debug": ["DEVICE_TYPE"]},
    "J-Link_OB_2VCOM":        {"debug": ["DEVICE_TYPE"]},
    "STLink_v2":              {"debug": ["DEVICE_TYPE"]},
    "STLink_v2_1":            {"debug": ["DEVICE_TYPE"]},
    "STLink_v3_Mini":         {"debug": ["DEVICE_TYPE"]},
    "STLink_v3":              {"debug": ["DEVICE_TYPE"]},
    "STLink_v3_2VCP":         {"debug": ["DEVICE_TYPE"]},
    "RP2040_Picoprobe":       {"debug": ["DEVICE_TYPE"]},
    "Atmel_EDBG":             {"debug": ["DEVICE_TYPE"]},
    "DAPLink":                {"debug": ["DEVICE_TYPE"]},
    "Olimex_ARM-USB-OCD-H":   {"debug": ["DEVICE_TYPE"]},
    "Olimex_ARM-USB-TINY-H":  {"debug": ["DEVICE_TYPE"]},
    "Olimex_ARM-USB-OCD":     {"debug": ["DEVICE_TYPE"]},
    "Olimex_ARM-USB-TINY":    {"debug": ["DEVICE_TYPE"]},
    "Acroname_8Port":         {"usb": ["0", "1", "2", "3", "4", "5", "6", "7"]},
    "Acroname_4Port":         {"usb": ["0", "1", "2", "3"]},
    "YKUSH_Hub":              {"usb": ["1", "2", "3"]},
    "YKUSH3_Hub":             {"usb": ["1", "2", "3"], "gpio": ["1", "2", "3"]},
    # The dock cascades two 4-port hubs; the upstream tier is entirely
    # internal (billboard, audio codec, NIC, inter-hub link), so only the
    # downstream tier's four external sockets are exposed.
    "Plugable_USB_Hub":       {"usb": ["1", "2", "3", "4"]},
    "Rigol_DL3021":           {"eload": ["1"]},
    "GWInstek_PEL3000":       {"eload": ["1"]},
    "Siglent_SDM3065X":       {"dmm": ["1"]},
    "Yocto_Watt":             {"watt-meter": ["0"]},
    "Joulescope_JS220":       {"watt-meter": ["0"], "energy-analyzer": ["0"]},
    "Nordic_PPK2":            {"watt-meter": ["0"], "energy-analyzer": ["0"]},
    "Nordic_nRF_Sniffer":     {"ble-sniffer": ["0"]},
    "Phidget":                {"thermocouple": ["0", "1", "2", "3"]},
    "YubiHSM_2":              {"hsm": ["0"]},
    "Prolific_USB_Serial":    {"uart": ["0"]},
    "SiLabs_CP210x":          {"uart": ["0"]},
    "FTDI_FT232R":            {"uart": ["0"]},
    "ESP32_JTAG_Serial":      {"uart": ["0"]},
}

# VID:PID → instrument name lookup (excludes instruments with duplicate PIDs)
_VIDPID_TO_NAME: Dict[tuple, str] = {}
for _name, _meta in SUPPORTED_USB.items():
    if _name in ("Rigol_DL3021", "Rigol_DP811", "Rigol_DP832"):
        continue  # differentiated by serial number, handled in _scan_usb
    if _meta["pid"] is None:
        continue  # vendor-wide entry, see _VID_ONLY_VENDORS
    _VIDPID_TO_NAME[(_meta["vid"].lower(), _meta["pid"].lower())] = _name

# ───────────  Vendors matched by id alone, with no product-id list  ───────────
#
# A vendor belongs here when it ships one driver across many product ids and
# keeps adding more: a per-PID allow-list for those does not fail loudly, it
# just makes working hardware invisible. The entry named here is the fallback
# used when the specific product id is unknown.
_VID_ONLY_VENDORS: Dict[str, str] = {
    "0ce9": "Picoscope",  # Pico Technology, all PicoScope series
}

_PICO_VID = "0ce9"

# Instruments controlled over their own USB CDC serial port (not a uart net).
_SERIAL_PORT_INSTRUMENTS = frozenset({"GWInstek_PEL3000"})

# scan_usb's marker for "the daemon has not been asked yet", since None is a
# real answer (no daemon).
_UNASKED = object()


def _read_sysfs(path: Path) -> Optional[str]:
    """Read a small sysfs attribute, returning None if it is unreadable."""
    try:
        return path.read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


# An 8-channel 4824 offers its first four. Every channel name above the
# daemon -- the CLI's --source, the web console, a math trace -- stops at D,
# so a net on E could be saved and then never addressed.
_PICO_MAX_CHANNELS = 4

# How long a scan waits on the scope daemon. The scan backs net creation, so a
# daemon that is up but busy must cost a short pause, not a hang.
_PICO_DAEMON_TIMEOUT = 1.5


def _pico_channel_count(model: str) -> int:
    """Number of analog channels for a PicoScope, from a model string.

    The fallback for when the scope daemon cannot say (_pico_daemon_capabilities),
    even after _pico_wait_for_open has given it time to open the unit.
    Pico's model numbers encode the channel count in the second digit:
    2204A and 3204D and 5242D are 2-channel, 2405A and 3403D and 5442D and
    6404 are 4-channel. But real units report a series name as their USB
    product string ("PicoScope 2000A series PC Oscilloscope"), because Pico's
    product ids are per series, not per model, so on most hardware this has
    no model number to read.

    Falls back to 2 for anything that does not parse. That under-reports a
    4-channel unit, and nothing corrects it later: the daemon's channel check
    only rejects channels, it never adds ones the scan missed. It is still the
    lesser error, since a channel that does not exist would be offered as a
    net and fail when someone drives it.
    """
    match = re.search(r'(\d)(\d)\d\d', model)
    if not match:
        return 2
    channels = int(match.group(2))
    if channels == 8:
        return _PICO_MAX_CHANNELS
    return channels if channels in (2, 4) else 2


# _pico_daemon_capabilities's answer for "the daemon is up but has no unit open
# yet", which is not the same as None: a scope on the bus is then one the
# daemon is about to open, or cannot.
_PICO_NOT_READY = object()

# How long a scan waits for the daemon to open a PicoScope that is on the bus.
# The daemon retries every 2 s and an open measured 3.8 s (firmware upload), so
# a scan made right after plugging one in would otherwise land in that gap,
# report the two-channel guess, and leave whoever asked -- the nets TUI scans
# once, at launch -- showing it for good.
_PICO_OPEN_WAIT = 8.0
_PICO_OPEN_POLL = 0.5

# After a wait that ran out, how long before the same units are waited on
# again. A scope the daemon cannot open (no driver, another program holding
# it) must not add _PICO_OPEN_WAIT to every scan.
_PICO_OPEN_WAIT_AGAIN = 60.0

# The units the last fruitless wait was for, and when it ended.
_pico_waited: Optional[tuple] = None


def _pico_daemon_capabilities():
    """What the scope daemon detected on the PicoScope it has open.

    The daemon opens the unit and reads its model from PICO_VARIANT_INFO, the
    only place a PicoScope says which model it is. Asking it is not a device
    open: the daemon accepts several clients and keeps the USB handle, so the
    scan does not disturb a capture in progress. None when the daemon is not
    running or does not answer in time, and _PICO_NOT_READY when it answers
    that it has no unit open.
    """
    try:
        from lager.measurement.scope import daemon_client
    except Exception:
        return None
    try:
        response = daemon_client.command("GetCapabilities",
                                         timeout=_PICO_DAEMON_TIMEOUT)
    except daemon_client.ScopeNotReady:
        return _PICO_NOT_READY
    except Exception:
        # Unreachable, timed out, or some other Error reply: all of them
        # leave the scan on the product-string fallback.
        #
        # KNOWN GAP, not yet fixed: a daemon that has just started does not
        # listen until its first open attempt ends (scope_thread.rs, spawn),
        # so for the 2-4 s after the box or the Mac host agent starts with a
        # PicoScope attached it is unreachable, not "not ready". A scan in
        # that window lands here, is not waited on, and lists a four-channel
        # scope with two. Waiting here instead would slow every scan on a box
        # with a scope and no daemon; the fix is for the daemon to listen
        # before it opens, so this window answers _PICO_NOT_READY too.
        return None
    capabilities = response.get("capabilities") if isinstance(response, dict) else None
    return capabilities if isinstance(capabilities, dict) else None


def _pico_wait_for_open(units: frozenset) -> Optional[dict]:
    """Give the daemon time to open a PicoScope it has not opened yet.

    Called when ``units`` (their sysfs names) are on the bus and the daemon
    said it has none open. Returns its capabilities once it does, or None
    after _PICO_OPEN_WAIT, or as soon as the daemon stops answering. A wait
    that runs out is not repeated for the same units for
    _PICO_OPEN_WAIT_AGAIN.
    """
    global _pico_waited
    if _pico_waited is not None:
        waited_for, ended = _pico_waited
        if units <= waited_for and time.monotonic() - ended < _PICO_OPEN_WAIT_AGAIN:
            return None
    deadline = time.monotonic() + _PICO_OPEN_WAIT
    while time.monotonic() < deadline:
        time.sleep(_PICO_OPEN_POLL)
        capabilities = _pico_daemon_capabilities()
        if capabilities is not _PICO_NOT_READY:
            _pico_waited = None
            return capabilities
    logger.warning(
        "the scope daemon did not open a PicoScope within %.0f s; "
        "listing it with the two-channel default", _PICO_OPEN_WAIT)
    _pico_waited = (units, time.monotonic())
    return None


def _pico_daemon_channels(serial: Optional[str], capabilities: Optional[dict],
                          only_pico: bool) -> Optional[int]:
    """The daemon's channel count, if its unit is this USB device.

    The daemon has one unit open, so on a box with two PicoScopes its count
    must not be applied to the other one. Serials decide when both sides have
    one; without them the answer is only trusted when there is a single
    PicoScope to be talking about.
    """
    if not capabilities:
        return None
    try:
        channels = int(capabilities.get("analog_channels") or 0)
    except (TypeError, ValueError):
        return None
    if channels < 1:
        return None
    theirs = str(capabilities.get("serial") or "").strip()
    if serial and theirs:
        if serial != theirs:
            return None
    elif not only_pico:
        return None
    return min(channels, _PICO_MAX_CHANNELS)


def _pico_devices(sys_usb: Path) -> frozenset:
    """The sysfs names of the attached PicoScopes, by vendor id."""
    return frozenset(dev.name for dev in sys_usb.iterdir()
                     if _read_sysfs(dev / "idVendor") == _PICO_VID)


# Vendors whose every device is one instrument family, matched when the exact
# VID:PID is not in the table. SEGGER ships J-Links under many PIDs, so a
# per-PID list keeps missing new probes; the udev rule
# (box/udev_rules/99-instrument.rules) matches VID 0x1366 alone for the same
# reason, and debug routing is already by VID (lager/debug/probes.py).
_VID_FALLBACK_NAME: Dict[str, str] = {
    "1366": "J-Link",
}

# ─────────────  Instruments addressed by USB topology, not serial  ─────────────
#
# Most instruments carry a unique iSerialNumber, so the VISA address below
# identifies them wherever they are plugged in. Hubs generally do not: an
# RTS5411 reports iSerial 0, and a Plugable dock enumerates TWO of them, so the
# generic form would synthesize the SAME address for both and neither would be
# addressable.
#
# For these, the sysfs topology path goes in the VISA serial slot behind a
# `port-` prefix that can never be mistaken for a real serial. The trade-off is
# the one serial_id.py already documents and accepts: the net is pinned to a
# physical box port, so moving the cable breaks it loudly instead of silently
# driving different hardware.
#
# A LabJack U3 is the other case: it reports no iSerial at all, so two U3s on
# one box would share `USB0::0x0CD5::0x0003::::INSTR` (#515). The box opens a
# `port-` U3 address by checking which USB port each open handle is on
# (lager/io/labjack_ud_handle.py).
_TOPOLOGY_ADDRESSED = {"Plugable_USB_Hub", "LabJack_U3"}

# Hubs that enumerate as more than one USB device for one physical dock: a
# cascaded second tier, or a SuperSpeed companion. Only the root tier is
# registered. Kept apart from _TOPOLOGY_ADDRESSED because a U3 is one device.
_MULTI_TIER_HUBS = {"Plugable_USB_Hub"}


def _vidpid_serial_unique(vid, pid, serial, own_dir_name):
    """True if *serial* identifies exactly one device of this vid:pid.

    Cannot reuse ``serial_id._serial_is_unique``: that module walks
    /sys/class/tty and a hub has no tty.
    """
    if not serial:
        return False
    seen = 0
    try:
        for d in Path("/sys/bus/usb/devices").iterdir():
            if ":" in d.name:
                continue
            try:
                if (d / "idVendor").read_text().strip().lower() != vid:
                    continue
                if (d / "idProduct").read_text().strip().lower() != pid:
                    continue
                if (d / "serial").read_text().strip() == serial:
                    seen += 1
            except OSError:
                continue
    except OSError:
        return False
    return seen == 1


def _has_same_model_parent(dev_dir, vid, pid):
    """True if this device's USB parent is the same vid:pid (a cascaded tier)."""
    try:
        parent = Path(os.path.realpath(dev_dir)).parent
        return ((parent / "idVendor").read_text().strip().lower() == vid
                and (parent / "idProduct").read_text().strip().lower() == pid)
    except OSError:
        return False


# Module-level so unit tests can point it at a fixture tree, matching
# plugable._SYS_USB. The rest of this file predates that and inlines the path.
_SYS_USB_DEVICES = Path("/sys/bus/usb/devices")


def _bus_controller_path(busnum):
    """Realpath of the host controller owning a USB bus, or None."""
    root = _SYS_USB_DEVICES / f"usb{busnum}"
    # realpath() normalises a path that does not exist, which would resolve
    # every bus to the same parent and pair unrelated hubs. Require the root hub.
    if not root.exists():
        return None
    try:
        return os.path.dirname(os.path.realpath(root))
    except OSError:
        return None


def _is_companion_of_seen(dev_name, seen_names):
    """True if this hub is the other virtual half of one already registered.

    UNTESTED PATH -- no SuperSpeed-linked dock has been available to exercise
    it. A hub linked at SuperSpeed enumerates as TWO virtual hubs, on different
    buses of the same host controller, at the same port path (`1-1.4` and
    `2-1.4`). Without this they would list as two instruments for one dock,
    which is the same ambiguity `_has_same_model_parent` removes for the
    cascaded tier.
    """
    bus, _, port_path = dev_name.partition("-")
    if not port_path:
        return False
    try:
        ours = _bus_controller_path(int(bus))
    except ValueError:
        return False
    if ours is None:
        return False
    for name in seen_names:
        other_bus, _, other_path = name.partition("-")
        if other_path != port_path or other_bus == bus:
            continue
        try:
            if _bus_controller_path(int(other_bus)) == ours:
                return True
        except ValueError:
            continue
    return False



# ---------------------------------------------------------------------------
#  UART tty helper
# ---------------------------------------------------------------------------

@with_timeout(seconds=2, default=None)
def _get_tty_for_usb_serial(serial_number: Optional[str]) -> Optional[str]:
    """Return the FIRST tty bound to a USB device with *serial_number*.

    Kept for back-compat with single-channel callers. For multi-channel
    chips (FT2232H, FT4232H, ESP32 CDC-ACM dual) use
    :func:`_get_ttys_for_usb_serial` to enumerate all interfaces.
    """
    ttys = _get_ttys_for_usb_serial(serial_number) or []
    if not ttys:
        return None
    # Sort by interface number so the result is deterministic across kernel
    # enumeration order (interface 0 wins on multi-channel chips).
    ttys.sort(key=lambda t: (t.get("interface", 0), t.get("path", "")))
    return ttys[0]["path"]


# Parses interface numbers out of sysfs USB paths like ``3-1:1.2`` (interface
# 2 on USB device 3-1). The colon separates device address from config:iface.
_USB_INTERFACE_RE = re.compile(r":\d+\.(\d+)$")


@with_timeout(seconds=2, default=None)
def _get_ttys_for_usb_serial(serial_number: Optional[str]):
    """Return ``[{'path', 'interface'}]`` for every tty bound to *serial_number*.

    Multi-channel FTDIs (FT2232H, FT4232H) expose one USB interface per
    MPSSE/UART channel, each backed by its own ``/dev/ttyUSB<N>`` (or
    ``ttyACM`` for CDC firmware). We walk every tty node, traverse the
    parent chain to find the USB device whose ``serial`` matches, and
    capture the interface number from the immediate child path
    (``...:1.<iface>``). Returns ``[]`` (not ``None``) on no matches.
    """
    if not serial_number:
        return []
    return _walk_ttys(match=lambda usb_dir: _read_sysfs_text(usb_dir / "serial") == serial_number)


@with_timeout(seconds=2, default=None)
def _get_ttys_for_usb_device(usb_device_path: Optional[Path]):
    """Return ``[{'path', 'interface'}]`` for every tty under *usb_device_path*.

    Sibling of :func:`_get_ttys_for_usb_serial` for the case where the
    physical USB device has no programmed serial number — typical for
    bare FT2232H/FT4232H chips whose EEPROM was never burnt. We still
    want to expose their UART interfaces in the TUI, so we match against
    the device's sysfs node (e.g. ``/sys/bus/usb/devices/3-1``) instead
    of its ``serial`` file. Each tty's parent chain is walked until we
    hit the same resolved sysfs path.

    Ambiguity caveat: when multiple identical chips of the same VID:PID
    are plugged in without serials, the caller is responsible for
    iterating each ``usb_device_path`` separately — this function only
    reports ttys for the one device it was given.
    """
    if not usb_device_path:
        return []
    try:
        target = usb_device_path.resolve()
    except OSError:
        return []
    return _walk_ttys(match=lambda usb_dir: usb_dir == target)


def _read_sysfs_text(path: Path) -> Optional[str]:
    """Best-effort non-blocking read of a sysfs string attribute."""
    if not path.exists():
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK)
        try:
            return os.read(fd, 256).decode("utf-8").strip()
        finally:
            os.close(fd)
    except (OSError, UnicodeDecodeError, BlockingIOError):
        return None


def _walk_ttys(*, match):
    """Walk ``/sys/class/tty`` and collect ttys whose parent USB device
    satisfies *match(usb_dir)*.

    *match* is invoked at each level of the parent chain with the
    resolved sysfs directory. The first level where *match* returns
    truthy wins; if no level matches before we cross out of the USB
    hierarchy, the tty is skipped. The interface number is harvested
    from the deepest ``:1.<N>`` segment crossed on the way up, which is
    always the USB interface this tty was bound to.
    """
    sys_tty = Path("/sys/class/tty")
    if not sys_tty.exists():
        return []
    matches = []
    for tty_dev in sys_tty.iterdir():
        try:
            if not tty_dev.name.startswith(("ttyUSB", "ttyACM")):
                continue
            device_path = tty_dev / "device"
            if not device_path.exists():
                continue

            resolved = device_path.resolve()

            iface_num = 0
            iface_match = _USB_INTERFACE_RE.search(resolved.name)
            if iface_match:
                iface_num = int(iface_match.group(1))

            usb_device = resolved
            for _ in range(10):
                im = _USB_INTERFACE_RE.search(usb_device.name)
                if im:
                    iface_num = int(im.group(1))

                # The USB device directory is the one with idVendor; stop
                # walking once we see it, regardless of match result, so
                # we don't keep climbing into the host controller.
                try:
                    is_usb_device = (usb_device / "idVendor").exists()
                except OSError:
                    is_usb_device = False

                try:
                    hit = bool(match(usb_device))
                except Exception:  # noqa: BLE001 — match callbacks are user-supplied
                    hit = False

                if hit:
                    matches.append({
                        "path": f"/dev/{tty_dev.name}",
                        "interface": iface_num,
                    })
                    break

                if is_usb_device:
                    # Reached the device root and didn't match — give up
                    # on this tty rather than crossing into the hub.
                    break

                usb_device = usb_device.parent
                if not usb_device or usb_device == Path("/sys"):
                    break
        except Exception:
            continue
    return matches


# ---------------------------------------------------------------------------
#  Core USB sysfs scan
# ---------------------------------------------------------------------------

def scan_usb() -> List[dict]:
    """Quick VID:PID scan via /sys/bus/usb/devices (Linux only)."""
    results: List[dict] = []
    # Topology-addressed hubs already emitted, for the SuperSpeed companion
    # dedupe below. Only meaningful if iteration order is stable, hence the sort.
    topology_seen: List[str] = []
    # Filled on the first PicoScope seen; most scans have none and never ask.
    pico_daemon: Any = _UNASKED
    pico_count = 0
    sys_usb = Path("/sys/bus/usb/devices")
    if not sys_usb.exists():
        return results

    def _bus_order(entry):
        """Sort by (bus, port path) so the same dock always registers the same
        half. Lexical sort alone would put bus 10 before bus 2."""
        bus, _, port_path = entry.name.partition("-")
        try:
            return (0, int(bus), port_path)
        except ValueError:
            return (1, 0, entry.name)

    for dev in sorted(sys_usb.iterdir(), key=_bus_order):
        try:
            vid_path = dev / "idVendor"
            pid_path = dev / "idProduct"
            serial_path = dev / "serial"
            if not (vid_path.exists() and pid_path.exists()):
                continue

            vid_fd = os.open(str(vid_path), os.O_RDONLY | os.O_NONBLOCK)
            vid = os.read(vid_fd, 64).decode("utf-8").strip().lower()
            os.close(vid_fd)

            pid_fd = os.open(str(pid_path), os.O_RDONLY | os.O_NONBLOCK)
            pid = os.read(pid_fd, 64).decode("utf-8").strip().lower()
            os.close(pid_fd)

            # Listed by _by_camera, which knows each camera's video node.
            if (vid, pid) in _WEBCAM_VIDPIDS:
                continue

            if ((vid, pid) not in _VIDPID_TO_NAME
                    and vid not in _VID_ONLY_VENDORS
                    and vid not in _VID_FALLBACK_NAME
                    and not (vid == "1ab1" and pid == "0e11")):
                continue

            serial = None
            if serial_path.exists():
                try:
                    serial_fd = os.open(str(serial_path), os.O_RDONLY | os.O_NONBLOCK)
                    serial = os.read(serial_fd, 256).decode("utf-8").strip()
                    os.close(serial_fd)
                except (OSError, UnicodeDecodeError):
                    serial = None
        except (OSError, UnicodeDecodeError, BlockingIOError):
            continue

        # Differentiate Rigol instruments sharing VID:PID 1ab1:0e11
        if vid == "1ab1" and pid == "0e11" and serial:
            serial_upper = serial.upper()
            if serial_upper.startswith("DL3"):
                meta_name = "Rigol_DL3021"
            elif serial_upper.startswith("DP8B") or serial_upper.startswith("DP83"):
                meta_name = "Rigol_DP832"
            elif serial_upper.startswith("DP8H") or serial_upper.startswith("DP81"):
                meta_name = "Rigol_DP811"
            elif serial_upper.startswith("DP82") or serial_upper.startswith("DP8G"):
                meta_name = "Rigol_DP821"
            else:
                meta_name = "Rigol_DP821"
        else:
            meta_name = _VIDPID_TO_NAME.get((vid, pid)) or _VID_FALLBACK_NAME.get(vid)
            if meta_name is None:
                # A vendor matched by id alone, with a product id we have no
                # specific entry for. Fall back to the vendor's generic entry
                # rather than dropping a device we can in fact drive.
                meta_name = _VID_ONLY_VENDORS.get(vid)
            if meta_name is None:
                continue

        meta = SUPPORTED_USB[meta_name]

        if meta_name == "Nordic_PPK2":
            address = f"ppk2:{serial or ''}"
        elif meta_name in _TOPOLOGY_ADDRESSED:
            slot = (serial if _vidpid_serial_unique(vid, pid, serial, dev.name)
                    else f"port-{dev.name}")
            address = f"USB0::0x{vid.upper()}::0x{pid.upper()}::{slot}::INSTR"
        else:
            address = f"USB0::0x{vid.upper()}::0x{pid.upper()}::{serial or ''}::INSTR"

        entry: dict = {
            "name": meta_name,
            "vid": vid,
            "pid": pid,
            "serial": serial,
            "address": address,
            "net_type": meta["net_type"],
        }

        if meta_name in CHANNEL_MAPS:
            # Copy per-role lists so callers can't mutate the catalog (same
            # guard as custom_instruments below). Handing out the dict itself
            # gave every same-model device ONE shared channel table, so the
            # per-device uart overwrite below made all of them report
            # whichever device iterdir() visited last -- and the clobbered
            # lists lived in module state, outliving the request (#213).
            entry["channels"] = {role: list(chs)
                                 for role, chs in CHANNEL_MAPS[meta_name].items()}

        if vid == _PICO_VID:
            # Every PicoScope series spans 2- and 4-channel models, so the
            # catalog cannot know the count from the entry name. Ask the
            # scope daemon, which read the model off the unit when it opened
            # it, and fall back to the USB product string. Neither is a
            # device open: the scan must not disturb a capture in progress.
            # Both lookups happen once per scan, however many units there are.
            if pico_daemon is _UNASKED:
                pico_units = _pico_devices(sys_usb)
                pico_count = len(pico_units)
                pico_daemon = _pico_daemon_capabilities()
                if pico_daemon is _PICO_NOT_READY:
                    pico_daemon = _pico_wait_for_open(pico_units)
            model = _read_sysfs(dev / "product")
            channels = _pico_daemon_channels(serial, pico_daemon,
                                             only_pico=pico_count == 1)
            if channels:
                variant = pico_daemon.get("model")
                if variant:
                    model = (variant if variant.lower().startswith("picoscope")
                             else "PicoScope %s" % variant)
            elif model:
                channels = _pico_channel_count(model)
            if model:
                entry["model"] = model
            if channels:
                # The scope itself is one net with no channel, which an
                # empty list says; the channels are numbered from 1.
                entry["channels"] = {
                    "scope": [],
                    "scope-channel": [str(n) for n in range(1, channels + 1)]}

        if "uart" in meta.get("net_type", []):
            # Resolve actual /dev/tty* paths so consumers (TUI, dispatcher)
            # don't have to invent bridge identifiers from raw interface
            # indices. Prefer the serial-keyed walk; fall back to the
            # sysfs-device-keyed walk when the chip has no programmed
            # serial (common on bare-bones FT4232H/FT2232H modules). The
            # caveat for the fallback is that multiple identical chips
            # without serials can't be told apart by the regex-based
            # address parser, so we keep them addressable here but the
            # rest of the stack will still need a unique serial to drive
            # OpenOCD / J-Link concurrently.
            if serial:
                ttys = _get_ttys_for_usb_serial(serial) or []
            else:
                ttys = _get_ttys_for_usb_device(dev) or []
            if ttys:
                # Sort by interface number so channel A is always first.
                # Multi-channel FTDIs (FT2232H, FT4232H) get one UART
                # option per interface; single-channel devices collapse
                # to a single entry.
                ttys.sort(key=lambda t: (t.get("interface", 0), t.get("path", "")))
                uart_channels = [t["path"] for t in ttys]
                if "channels" in entry:
                    entry["channels"]["uart"] = uart_channels
                else:
                    entry["channels"] = {"uart": uart_channels}
                # tty_path stays single-valued for back-compat with
                # consumers that only look at the primary interface.
                entry["tty_path"] = uart_channels[0]
                entry["tty_paths"] = uart_channels
            elif meta.get("net_type") == ["uart"]:
                # UART-only chip with no enumerable tty — skip entirely.
                continue
            else:
                # Multi-role chip (FT4232H, FT2232H, FT232H) without any
                # enumerable tty. Drop the UART role entirely so the TUI
                # never offers a UART option that can't be addressed.
                # Other roles (debug/spi/i2c) keep working.
                if "uart" in entry.get("channels", {}):
                    entry["channels"] = {
                        k: v for k, v in entry["channels"].items() if k != "uart"
                    }
        elif meta_name in _SERIAL_PORT_INSTRUMENTS:
            # Not a uart, but the tty is the instrument's control port. Listing
            # it puts it in the arm probe's exclusion set (list_instruments).
            ttys = (_get_ttys_for_usb_serial(serial) if serial
                    else _get_ttys_for_usb_device(dev)) or []
            if ttys:
                ttys.sort(key=lambda t: (t.get("interface", 0), t.get("path", "")))
                entry["tty_path"] = ttys[0]["path"]
                entry["tty_paths"] = [t["path"] for t in ttys]

        # One dock = one instrument = one address = one lock key. A Plugable
        # dock cascades two identical hubs; surfacing both would show the dock
        # twice in `lager instruments`, make `nets add`'s address lookup
        # ambiguous, and split dispatcher.states' per-hub grouping across two
        # halves of the same physical device. The driver resolves the
        # downstream tier itself, so only the root tier is registered.
        if meta_name in _MULTI_TIER_HUBS:
            if _has_same_model_parent(dev, vid, pid):
                continue
            # Same reasoning one level out: a SuperSpeed-linked hub is two
            # virtual hubs for one physical device. The driver drives both
            # halves from the one registered address.
            if _is_companion_of_seen(dev.name, topology_seen):
                continue
            topology_seen.append(dev.name)

        results.append(entry)

    return results


# ---------------------------------------------------------------------------
#  Camera detection
# ---------------------------------------------------------------------------

_WEBCAM_VIDPIDS = {
    (_meta["vid"].lower(), _meta["pid"].lower())
    for _meta in SUPPORTED_USB.values()
    if "webcam" in _meta["net_type"]
}

# What a camera SUPPORTED_USB does not name is listed as. The CLI's
# INSTRUMENT_NET_MAP has to carry this name too.
GENERIC_WEBCAM_NAME = "UVC_Camera"


def _read_sysfs_attr(path: Path) -> Optional[str]:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _by_camera(v4l_root: Path = Path("/sys/class/video4linux"),
               sound_root: Path = Path("/sys/class/sound")) -> List[dict]:
    """Detect USB cameras and their /dev/video capture nodes.

    Any USB video class device is a camera, whether or not SUPPORTED_USB names
    it, except the HDMI capture cards below: they are UVC too, and belong to a
    scope's live view. A card missing from CAPTURE_CARDS is listed as a camera.

    A camera with a serial of its own keeps a VISA address. One with no serial,
    or a serial it shares with another camera here, is addressed by its USB
    port, since nothing else tells it apart.

    A camera whose USB device has a sound card that can record is also listed
    with an ``audio`` channel, the ``hw:CARD=<id>`` its microphone net saves.
    """
    sound_cards = {}
    if _audio_id is not None:
        sound_cards = {card["port_path"]: card
                       for card in _audio_id.usb_audio_cards(sound_root)
                       if _audio_id.can_record(card, sound_root)}
    cameras = [
        device for device in _video_id.usb_video_devices(v4l_root)
        if (device["vid"], device["pid"]) not in CAPTURE_CARDS
        and ((device["vid"], device["pid"]) in _WEBCAM_VIDPIDS or device["uvc"])
    ]
    identities = Counter(
        (camera["vid"], camera["pid"], camera["serial"]) for camera in cameras)
    results: List[dict] = []
    for camera in cameras:
        vid, pid, serial = camera["vid"], camera["pid"], camera["serial"]
        if serial and identities[(vid, pid, serial)] == 1:
            address = f"USB0::0x{vid.upper()}::0x{pid.upper()}::{serial}::INSTR"
        else:
            address = f"{_video_id.PORT_ADDRESS_PREFIX}{camera['port_path']}"
        name = _VIDPID_TO_NAME.get((vid, pid), GENERIC_WEBCAM_NAME)
        net_type = ["webcam"]
        channels = {"webcam": [camera["node"]]}
        card = sound_cards.get(camera["port_path"])
        if card:
            net_type.append("audio")
            channels["audio"] = [_audio_id.alsa_channel(card)]
        results.append({
            "name": name,
            "vid": vid,
            "pid": pid,
            "serial": serial,
            "product": camera["product"],
            "port_path": camera["port_path"],
            "address": address,
            "net_type": net_type,
            "channels": channels,
        })
    return results


# ---------------------------------------------------------------------------
#  Microphones that are not part of a camera
# ---------------------------------------------------------------------------

def _by_microphone(listed_ports: AbstractSet[str] = frozenset(),
                   sound_root: Path = Path("/sys/class/sound")) -> List[dict]:
    """Detect USB microphones and audio interfaces, one entry per USB device.

    Any USB sound card that can record is listed, under one name for all
    models. *listed_ports* are the USB ports of devices the scan already lists
    with their sound cards accounted for: cameras, whose microphone is a
    channel of the camera, and HDMI capture cards, whose sound is the HDMI
    source's.

    Addressing follows ``_by_camera``: the serial when the device has one of
    its own, else the USB port.
    """
    if _audio_id is None:
        return []
    devices: Dict[str, List[dict]] = {}
    for card in _audio_id.usb_audio_cards(sound_root):
        if card["port_path"] not in listed_ports and _audio_id.can_record(card, sound_root):
            devices.setdefault(card["port_path"], []).append(card)
    identities = Counter(
        (cards[0]["vid"], cards[0]["pid"], cards[0]["serial"]) for cards in devices.values())
    results: List[dict] = []
    for port_path, cards in devices.items():
        vid, pid, serial = cards[0]["vid"], cards[0]["pid"], cards[0]["serial"]
        # A colon separates the fields of a VISA address.
        if serial and ":" not in serial and identities[(vid, pid, serial)] == 1:
            address = f"USB0::0x{vid.upper()}::0x{pid.upper()}::{serial}::INSTR"
        else:
            address = f"{_video_id.PORT_ADDRESS_PREFIX}{port_path}"
        results.append({
            "name": _audio_id.GENERIC_MICROPHONE_NAME,
            "vid": vid,
            "pid": pid,
            "serial": serial,
            "product": cards[0]["product"],
            "port_path": port_path,
            "address": address,
            "net_type": ["audio"],
            "channels": {"audio": [_audio_id.alsa_channel(card) for card in cards]},
        })
    return results


# ---------------------------------------------------------------------------
#  HDMI capture cards
# ---------------------------------------------------------------------------

# USB HDMI capture cards a scope's HDMI output can be paired with, for its
# live view. Kept out of SUPPORTED_USB: a card is not an instrument a net is
# made for, and two cards of one model usually share VID, PID and an empty
# serial, so listing them by catalog would merge them into one entry. They
# are told apart by the USB port they are plugged into instead.
CAPTURE_CARDS: Dict[tuple, str] = {
    ("534d", "2109"): "HDMI_Capture_MS2109",
    ("345f", "2130"): "HDMI_Capture_MS2130",
    ("0fd9", "0066"): "HDMI_Capture_Elgato_Cam_Link_4K",
}


def _by_capture_card(v4l_root: Path = Path("/sys/class/video4linux")) -> List[dict]:
    """Detect HDMI capture cards, one entry per card, named by USB port.

    The port is what a scope net records to find its card again: it does not
    change when the box enumerates devices in a different order, which the
    ``/dev/videoN`` number does.
    """
    results: List[dict] = []
    seen_devices: set = set()
    video_nodes = sorted(
        v4l_root.glob("video*"),
        key=lambda p: int(p.name.replace("video", "")),
    )
    for node in video_nodes:
        try:
            usb_dev = (node / "device").resolve().parent
        except OSError:
            continue
        vid = _read_sysfs_attr(usb_dev / "idVendor")
        pid = _read_sysfs_attr(usb_dev / "idProduct")
        if not vid or not pid:
            continue
        vid, pid = vid.lower(), pid.lower()
        name = CAPTURE_CARDS.get((vid, pid))
        if name is None or str(usb_dev) in seen_devices:
            continue
        seen_devices.add(str(usb_dev))
        port_path = usb_dev.name
        results.append({
            "name": name,
            "vid": vid,
            "pid": pid,
            "serial": _read_sysfs_attr(usb_dev / "serial"),
            "product": _read_sysfs_attr(usb_dev / "product"),
            "port_path": port_path,
            "address": f"usb-port:{port_path}",
            "net_type": ["capture"],
            "channels": {"capture": [f"/dev/{node.name}"]},
        })
    return results


# ---------------------------------------------------------------------------
#  Dexarm (robotic arm) handshake detection
# ---------------------------------------------------------------------------

_DEX_BAUD = 115200

# The Dexarm presents an STM32 Virtual COM Port. This pair is deliberately NOT
# in SUPPORTED_USB: that table drives scan_usb, and 0483:5740 is a generic VCP
# id other hardware also uses, so a catalog entry would mis-name those. Here it
# decides only who is worth a handshake -- and it is the same pair the
# synthesized address below carries, so the two cannot drift.
_DEXARM_VID = "0483"
_DEXARM_PID = "5740"

# Wall-clock budget for the whole probe. with_timeout() enforces this only on
# the main thread (see its comment); _by_handshake re-checks it in the loop
# because the path that actually runs -- a threaded HTTP worker serving
# /instruments/list -- gets no signal-based timeout at all.
_HANDSHAKE_BUDGET_S = 10


def _arm_probe_mode() -> str:
    """How aggressively to hunt for a Dexarm. Read from ``LAGER_ARM_PROBE``.

    The handshake writes G-code into a serial port, so who it is allowed to
    write to is a safety question, not a tuning one:

        mode     vid:pid gate  exclusion set  exclusive open  DTR high, RTS low
        auto     on            on             on              on
        force    OFF           on             on              on
        off      (no probe at all)

    ``force`` is NOT "the old behaviour" -- it widens the candidate list back
    to every tty and nothing else. The exclusion set, the exclusive open and
    the modem-line settings stay on in every mode, so no setting of this
    variable can put G-code into a port another process holds with an
    exclusive lock. DTR is asserted because the Dexarm does not answer without
    it (see _by_handshake).

    Read per call rather than at import so an operator can change it without
    restarting the box. Anything unrecognized means ``auto``.
    """
    mode = os.environ.get("LAGER_ARM_PROBE", "auto").strip().lower()
    return mode if mode in ("auto", "force", "off") else "auto"


def _dexarm_record(port: str, serial_number: str) -> dict:
    """The instrument record for a Dexarm on ``port``."""
    return {
        "name": "Rotrix_Dexarm",
        "address": f"USB0::0x{_DEXARM_VID}::0x{_DEXARM_PID}::{serial_number}::INSTR",
        "net_type": ["arm"],
        "channels": {"arm": [port]},
    }


def _saved_arm_serials() -> set:
    """USB serials of every arm a saved net already points at.

    ``_by_handshake`` lists these arms from their USB identity and writes
    nothing to them. hardware_service keeps a saved arm's port open between
    commands, without an exclusive lock, so a handshake can land in the middle
    of a command and take the arm's reply. The command then fails with
    "device reports readiness to read but returned no data".

    Guarded like ``_saved_net_ttys``: if saved nets are unreadable, every arm
    gets a handshake, as before this set existed.
    """
    serials = set()
    try:
        from lager.nets.net import Net
        from lager.automation.arm.rotrics import Dexarm
        saved = Net.list_saved()
    except Exception:
        logger.exception("arm probe: saved nets unreadable; every arm gets a handshake")
        return serials
    for rec in saved or []:
        if isinstance(rec, dict) and rec.get("role") == "arm":
            serial_number = Dexarm.serial_from_net_record(rec)
            if serial_number:
                serials.add(serial_number)
    return serials


def _dexarm_serials_by_tty() -> Dict[str, Any]:
    """``{tty: usb serial}`` for every live tty whose parent is a Dexarm VCP.

    Membership is the handshake gate; the value is the serial the arm's VISA
    address needs, which is why one lookup serves both. Fails closed -- empty
    on any failure, and a tty whose VID:PID cannot be resolved is simply not a
    candidate. An unrecognized USB-serial chip (a CH340, an FT230X, a vendor
    CDC bridge, anything absent from SUPPORTED_USB) is invisible to scan_usb
    and so never reaches the exclusion set, which is exactly how a DUT console
    used to get written to. Identity, not absence-from-a-list, is what earns a
    handshake.

    Reuses serial_id.list_cables(): pure sysfs, no subprocess, no port opened,
    and one record per tty, so every channel of a multi-interface chip is
    covered without adding a fourth sysfs tty walk (serial_id.py:22).
    """
    if _serial_id is None:
        return {}
    try:
        cables = _serial_id.list_cables()
    except Exception:
        logger.exception("arm probe: cable enumeration failed; probing nothing")
        return {}
    return {
        c["tty"]: c.get("serial")
        for c in cables
        if c.get("vid") == _DEXARM_VID and c.get("pid") == _DEXARM_PID and c.get("tty")
    }


_HANDSHAKE_REPLY_S = 1.0


def _read_handshake_reply(ser, budget_s: float = _HANDSHAKE_REPLY_S) -> str:
    """Return the first reply line that is not an idle ``wait``, or "".

    Firmware V2.4.x prints ``wait`` once a second while idle. One landing
    between the buffer reset and the M105 reply was read as the whole reply,
    and the arm was skipped as "no arm reply". The read continues past such
    lines, inside the same one-second budget the single read had.
    """
    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        line = ser.read_until(b"\n").decode(errors="ignore")
        if not line:
            return ""
        if line.strip() in ("", "wait"):
            continue
        return line
    return ""


@with_timeout(seconds=_HANDSHAKE_BUDGET_S, default=[])
def _by_handshake(*, exclude: Optional[set] = None,
                  known_arm_serials: Optional[set] = None) -> List[dict]:
    """Find a Dexarm by writing M105 at it and reading the reply.

    This is the only scan step that WRITES to hardware, so it is gated three
    ways: the port must look like a Dexarm, must not be owned by anything the
    box knows about, and must not be held by another process.

    An arm whose USB serial is in ``known_arm_serials`` (a saved arm net
    already points at it) is listed from its sysfs identity with no write at
    all; see ``_saved_arm_serials``.
    """
    mode = _arm_probe_mode()
    if mode == "off":
        logger.info("arm probe: disabled (LAGER_ARM_PROBE=off)")
        return []

    try:
        from serial import Serial
    except ImportError:
        return []

    results = []
    exclude = exclude or set()
    known = {str(s) for s in (known_arm_serials or ()) if s}
    ports = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))

    # One sysfs pass serves both the gate and the serial fallback below.
    dexarm_serials = _dexarm_serials_by_tty()

    skipped = {p: "owned" for p in ports if p in exclude}
    candidates = [p for p in ports if p not in exclude]
    if mode != "force":
        for p in candidates:
            if p not in dexarm_serials:
                skipped[p] = "not a Dexarm vid:pid"
        candidates = [p for p in candidates if p in dexarm_serials]

    probed = []
    listed = []
    deadline = time.monotonic() + _HANDSHAKE_BUDGET_S
    for port in candidates:
        saved_serial = dexarm_serials.get(port)
        if saved_serial and str(saved_serial) in known:
            # A saved arm net already identified this arm. List it and write
            # nothing: hardware_service may be in the middle of a command on
            # this port.
            results.append(_dexarm_record(port, saved_serial))
            listed.append(port)
            continue
        if time.monotonic() >= deadline:
            skipped[port] = "probe budget spent"
            continue
        try:
            # Construct unopened so the modem lines are set BEFORE the port is
            # opened. exclusive= takes pyserial's non-blocking flock, the same
            # lock UARTBridge holds -- without it pyserial skips the flock
            # branch entirely and opens straight through a live session's lock.
            #
            # DTR must be ASSERTED: a CDC-ACM device gates its transmitter on
            # it, and the Dexarm is measurably silent without it (dtr=False ->
            # no reply at all; dtr=True -> "ok T:..."). RTS is not required and
            # stays low. What protects a board wired for DTR/RTS auto-reset is
            # the vid:pid gate above, which is strictly stronger than holding a
            # line low would be: in auto mode the probe never opens a port that
            # is not already a Dexarm. LAGER_ARM_PROBE=force drops that gate and
            # so can reset such a board -- which is why it is opt-in.
            ser = Serial(port=None, baudrate=_DEX_BAUD, timeout=1, exclusive=True)
            ser.port = port
            ser.dtr = True
            ser.rts = False
            ser.open()
        except Exception as exc:
            # A held port surfaces as SerialException carrying EAGAIN/EBUSY;
            # everything else (vanished node, permissions) is equally a skip.
            skipped[port] = "busy or unopenable: %s" % (exc,)
            continue

        probed.append(port)
        try:
            time.sleep(0.01)
            ser.reset_input_buffer()
            ser.reset_output_buffer()
            ser.write(b"M105\n")
            # Block for the reply rather than sleeping a fixed 10 ms and
            # reading whatever happened to arrive: the arm answers in more
            # than 10 ms, so the old sleep-then-read_all() raced it and
            # concluded "no reply" against hardware that was about to answer.
            resp = _read_handshake_reply(ser)
        except Exception as exc:
            skipped[port] = "handshake failed: %s" % (exc,)
            continue
        finally:
            try:
                ser.close()
            except Exception:
                pass

        if "ok" not in resp.lower() and "dexarm" not in resp.lower():
            skipped[port] = "no arm reply"
            continue

        # udevadm reads the udev runtime database, which a container without
        # /run/udev mounted does not have -- it answers with the device's P:/M:
        # lines and no E: properties at all, so ID_SERIAL_SHORT and friends are
        # simply absent and an arm that just answered the handshake was thrown
        # away here. sysfs carries the same serial and is readable either way,
        # so fall back to the value list_cables() already read.
        serial_number = _get_serial_by_port(port) or dexarm_serials.get(port)
        if not serial_number:
            skipped[port] = "answered but has no USB serial"
            continue

        results.append(_dexarm_record(port, serial_number))

    logger.info(
        "arm probe (mode=%s): listed saved arms on %s without a write; "
        "wrote M105 to %s; skipped %s; found %d",
        mode, listed or "nothing", probed or "nothing", skipped or "nothing",
        len(results),
    )
    return results


def _get_serial_by_port(port: str) -> Optional[str]:
    try:
        output = subprocess.check_output(
            ["udevadm", "info", "-q", "all", "-n", port],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        for key in ["ID_SERIAL_SHORT", "ID_SERIAL", "ID_USB_SERIAL"]:
            match = re.search(fr"{key}=(\w+)", output)
            if match:
                return match.group(1)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
#  Merge helper
# ---------------------------------------------------------------------------

def merge_or_append(entry: dict, instruments: List[dict]) -> None:
    """Merge *entry* into *instruments* by VID+PID+serial, or append."""
    for existing in instruments:
        if (existing.get("vid") == entry.get("vid") and
                existing.get("pid") == entry.get("pid") and
                existing.get("serial") == entry.get("serial")):
            if "channels" in entry:
                # Re-own the lists before appending: a record built without
                # the scan-time copy above (an older caller, a test double)
                # may still alias catalog lists, and appending into those
                # would edit CHANNEL_MAPS itself (#213).
                existing["channels"] = {net: list(ch) for net, ch
                                        in (existing.get("channels") or {}).items()}
                for net, ch in entry["channels"].items():
                    existing["channels"].setdefault(net, [])
                    for c in ch:
                        if c not in existing["channels"][net]:
                            existing["channels"][net].append(c)
            n1 = existing.get("net_type", [])
            n2 = entry.get("net_type", [])
            if not isinstance(n1, list):
                n1 = [n1]
            if not isinstance(n2, list):
                n2 = [n2]
            existing["net_type"] = list(dict.fromkeys(n1 + n2))
            return
    instruments.append(entry)


# ---------------------------------------------------------------------------
#  Custom (user-assigned) devices
# ---------------------------------------------------------------------------
# A cable the scanner can't classify on its own (e.g. a Rigol DP711 reached
# through a generic Prolific USB-serial adapter) can be manually assigned to a
# catalog instrument with ``lager nets assign``. Assignments persist in
# /etc/lager/custom_devices.json; each one whose cable is currently plugged in
# is surfaced here as a synthetic instrument record so the normal ``nets add``
# / TUI flows light up without special-casing.
# The CLI-side half of this duplication (``cli/impl/query_instruments.py``)
# was deleted in the :9000 migration, so this is now the only copy.

def custom_instruments() -> List[dict]:
    """Synthetic instrument records for live custom-device assignments."""
    if _custom_store is None:
        return []
    results: List[dict] = []
    for rec in _custom_store.load():
        entry = _catalog.get_device(rec.get("instrument"))
        if not entry:
            # Stale assignment (instrument no longer in the catalog) — skip.
            continue
        tty = _serial_id.resolve_tty(
            rec.get("vid"), rec.get("pid"),
            serial=rec.get("serial"), port_path=rec.get("port_path"),
        )
        if not tty:
            # Cable not currently plugged in; the scan only reports live HW.
            continue
        try:
            address = _custom_store.address_for(rec)
        except ValueError:
            continue
        results.append({
            "name": rec["instrument"],
            "vid": rec.get("vid"),
            "pid": rec.get("pid"),
            "serial": rec.get("serial"),
            "address": address,
            "net_type": list(entry.get("roles", [])),
            # Copy per-role lists so callers can't mutate the catalog.
            "channels": {role: list(chs)
                         for role, chs in (entry.get("channels") or {}).items()},
            "tty_path": tty,
            "custom": True,
        })
    return results


def _apply_custom_devices(instruments: List[dict], custom: List[dict]) -> List[dict]:
    """Add custom-device records, replacing their generic cable records.

    An assigned cable must not also be offered as a generic UART adapter —
    both records would point at the same tty, and a UART net opening it would
    fight the instrument driver. Only UART-only entries are suppressed;
    multi-role chips (e.g. FTDI debug+uart) keep their generic record.
    """
    if not custom:
        return instruments
    custom_ttys = {dev["tty_path"] for dev in custom if dev.get("tty_path")}
    kept = []
    for inst in instruments:
        ttys = set(inst.get("tty_paths") or [])
        if inst.get("tty_path"):
            ttys.add(inst["tty_path"])
        if inst.get("net_type") == ["uart"] and ttys & custom_ttys:
            continue
        kept.append(inst)
    kept.extend(custom)
    return kept


# ---------------------------------------------------------------------------
#  Top-level scan
# ---------------------------------------------------------------------------

def _instrument_ttys(records: List[dict]) -> set:
    """Every tty the given instrument records own.

    Both keys, not just one: ``tty_path`` is only the primary (lowest-numbered)
    interface, kept single-valued for back-compat, while ``tty_paths`` is the
    full list. Reading ``tty_path`` alone leaves channels B/C/D of an
    FT2232H/FT4232H unprotected. This is the union _apply_custom_devices
    already does.
    """
    ttys = set()
    for rec in records:
        ttys.update(rec.get("tty_paths") or [])
        if rec.get("tty_path"):
            ttys.add(rec["tty_path"])
    return ttys


def _saved_net_ttys() -> set:
    """Every tty owned by a saved uart net.

    Deliberately more permissive than ``has_durable_identity()``. That
    predicate is False for a net pinned to a bare ``/dev/ttyUSB0`` with no
    ``usb_identity`` snapshot, so ``list_saved()`` attaches no ``live_path`` to
    it -- and those legacy records are the ones most likely to exist on a
    deployed box, because the snapshot is only written for nets saved since
    that code landed and only when the device was plugged in at save time. A
    stale tty in an exclusion set costs nothing; a missing one is a G-code
    write into a live console.

    Note this layer cannot be load-bearing on its own: the cache behind
    list_saved() turns a missing, corrupt or unreadable saved_nets.json into
    an empty list, indistinguishable from "no nets saved". The VID:PID gate in
    _dexarm_serials_by_tty is what actually confines the probe.

    Imported lazily and guarded so usb_scanner stays loadable standalone,
    without the lager package (test_usb_scanner_uart_fallback.py does exactly
    that), and so a partial deployment degrades to "no saved nets".
    """
    ttys = set()
    try:
        from lager.nets.net import Net
        from lager.protocols.uart.uart_net import live_uart_path
        saved = Net.list_saved()
    except Exception:
        logger.exception("arm probe: saved nets unreadable; exclusion set is scan-only")
        return ttys

    for rec in saved or []:
        if not isinstance(rec, dict) or rec.get("role") != "uart":
            continue
        # live_path is present only when list_saved could resolve it; ask
        # directly otherwise, since it is cheap and returns None rather than
        # raising for a record it cannot resolve.
        live = rec.get("live_path") or live_uart_path(rec)
        if live:
            ttys.add(live)
        # pin is polymorphic: a tty path, a USB serial number, or a JSON
        # number. Only the path form is a tty, hence the isinstance guard.
        pin = rec.get("device_path") or rec.get("pin") or ""
        if isinstance(pin, str) and pin.startswith("/dev/"):
            ttys.add(pin)
            # A /dev/serial/by-id/... pin names the same port the probe globs
            # as /dev/ttyUSBn; exclude both spellings.
            try:
                ttys.add(os.path.realpath(pin))
            except Exception:
                pass
    return ttys


def list_instruments() -> List[dict]:
    """Return all detected instruments, sorted by name."""
    if os.environ.get("LAGER_HOSTLINK") == "1":
        # This container has no USB; the host agent runs this scan instead.
        from lager.hostlink.usb_proxy import list_instruments as host_instruments
        return host_instruments()
    custom = custom_instruments()
    instruments = scan_usb()
    # Everything the box knows owns a tty joins the handshake exclusion set:
    # writing G-code at a bench instrument (e.g. a DP711 supply) could actuate
    # it, and writing it at a saved uart net corrupts a live DUT console.
    uart_ports = _instrument_ttys(instruments) | _instrument_ttys(custom)
    uart_ports |= _saved_net_ttys()
    # An arm that a saved arm net points at is listed without a handshake;
    # see _saved_arm_serials.
    for dex in _by_handshake(exclude=uart_ports,
                             known_arm_serials=_saved_arm_serials()):
        merge_or_append(dex, instruments)
    # Appended, not merged: identical cameras, cards and microphones differ only
    # by their port.
    video = _by_camera() + _by_capture_card()
    instruments.extend(video)
    instruments.extend(_by_microphone({d["port_path"] for d in video}))
    instruments = _apply_custom_devices(instruments, custom)
    instruments.sort(key=lambda d: (d["name"], d.get("address", "")))
    return instruments
