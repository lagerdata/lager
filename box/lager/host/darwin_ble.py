# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""BLE and BluFi on a macOS host agent, through Core Bluetooth.

The Box's handlers (``lager.http_handlers.ble`` and ``blufi``) run here
unchanged, with bleak's Core Bluetooth backend in place of BlueZ. Two things
differ on a Mac, and ``install`` points the handlers at this module for them:

- **Addresses.** macOS never shows a device's Bluetooth address. bleak names
  each device by a UUID that this Mac made up, and another Mac uses another.
  A device is addressed by that UUID, as ``lager ble scan`` lists it here; a
  ``XX:XX:XX:XX:XX:XX`` address is refused with that explanation.
- **Errors.** The BlueZ advice a Linux Box gives does not apply. A Mac's
  reasons are the Bluetooth permission for the agent, Bluetooth being off,
  and pairing, which macOS does itself.

Only the agent calls ``install``.
"""
from __future__ import annotations

import re

# How macOS names a device: an NSUUID, upper case on output.
UUID_ADDRESS = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
MAC_ADDRESS = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")

MAC_ON_A_MAC = (
    "macOS does not show Bluetooth addresses, so {address} cannot be found on a "
    "Mac Box. Run `lager ble scan` for this Box and use the device's address from "
    "that list: a UUID this Mac gives the device")
BAD_ADDRESS = ("Invalid BLE address format. On a Mac Box, use the device's UUID "
               "from `lager ble scan`")
NOT_ALLOWED = (
    "The Lager host agent may not use Bluetooth. In System Settings > Privacy & "
    "Security > Bluetooth, turn it on for the agent, then run the command again")
OFF_OR_ASKING = (
    "Bluetooth is off or not ready on this Mac. Turn it on; if macOS just asked "
    "whether the Lager host agent may use Bluetooth, click Allow. Then run the "
    "command again")
NO_PAIRING = (
    "A Mac Box cannot pair on request: macOS pairs a device itself when the "
    "device first asks for an encrypted link. Use a characteristic that needs "
    "encryption, and allow the pairing if macOS asks")


def require_address(params):
    """``ble._require_address`` for a Mac: the device's UUID, as macOS names it."""
    address = (params or {}).get("address") or ""
    if not isinstance(address, str):
        raise ValueError(BAD_ADDRESS)
    if MAC_ADDRESS.fullmatch(address):
        raise ValueError(MAC_ON_A_MAC.format(address=address))
    if not UUID_ADDRESS.fullmatch(address):
        raise ValueError(BAD_ADDRESS)
    return address.upper()


def hint(exc):
    """A Mac's reason for a Bluetooth failure, or None to report it as it is."""
    text = str(exc)
    if "not authorized" in text:
        return NOT_ALLOWED
    if "turned off" in text:
        return OFF_OR_ASKING
    if "Pairing is not available" in text:
        return NO_PAIRING
    return None


def install() -> None:
    """Point the BLE and BluFi handlers at a Mac's addresses and reasons."""
    from lager.http_handlers import ble, blufi

    ble._require_address = require_address
    ble.bluez_unavailable_hint = hint
    blufi.bluez_unavailable_hint = hint
