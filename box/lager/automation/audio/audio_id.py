# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Durable identity for USB sound cards, the audio twin of ``video_id``.

An ALSA card *number* is not stable: it depends on the order the kernel
enumerates devices. An audio net therefore finds its card again from the net's
address on each use, and the card id saved with the net is only a fallback for
an address that cannot name one device.

Addresses are the camera schemes (see ``lager.devices.video_id``), because a
camera's microphone sits on the same USB device as the camera. A microphone or
an audio interface with no camera uses the same two:

    USB0::0x<vid>::0x<pid>::<serial>::INSTR
    usb-port:<sysfs-port-path>

This reads sysfs only, so it is safe in instrument scans and never opens the
card.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

from ...devices.video_id import PORT_ADDRESS_PREFIX, _VISA_ADDRESS

SOUND_ROOT = Path("/sys/class/sound")

# What a USB sound card that is not on a camera is listed as. The CLI's
# INSTRUMENT_NET_MAP has to carry this name too.
GENERIC_MICROPHONE_NAME = "USB_Microphone"

_CARD_NAME = re.compile(r"card(\d+)")


class AudioDeviceNotFound(RuntimeError):
    """The sound card a net names is not on the box."""


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def usb_audio_cards(sound_root: Path = SOUND_ROOT) -> List[dict]:
    """Every USB sound card, one record each, ordered by card number.

    ``cardN`` links to ``.../<usb-device>/<interface>/sound/cardN``, so the
    card's USB device is three directories above the resolved link target
    (``sound``, then the interface, then the device).
    Cards with no USB device behind them (onboard audio, HDMI) are skipped.
    """
    cards = []
    for entry in sound_root.glob("card*"):
        match = _CARD_NAME.fullmatch(entry.name)
        if match:
            cards.append((int(match.group(1)), entry))

    found: List[dict] = []
    for number, entry in sorted(cards, key=lambda item: item[0]):
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        usb_dev = resolved.parent.parent.parent
        vid = _read(usb_dev / "idVendor")
        pid = _read(usb_dev / "idProduct")
        if not vid or not pid:
            continue
        found.append({
            "card": number,
            "id": _read(entry / "id") or "card%d" % number,
            "vid": vid.lower(),
            "pid": pid.lower(),
            "serial": _read(usb_dev / "serial"),
            "product": _read(usb_dev / "product"),
            "port_path": usb_dev.name,
        })
    return found


def can_record(card: dict, sound_root: Path = SOUND_ROOT) -> bool:
    """Whether *card* has the capture device ``arecord`` opens, device 0.

    A headphone adapter or a USB speaker is a sound card with playback only.
    """
    return (sound_root / ("pcmC%dD0c" % card["card"])).exists()


def alsa_channel(card: dict) -> str:
    """The channel string a net saves for *card*: ``hw:CARD=<id>``."""
    return "hw:CARD=%s" % card["id"]


def _card_for_channel(cards: List[dict], saved: str) -> Optional[dict]:
    match = re.fullmatch(r"(?:plug)?hw:CARD=([^,]+)(?:,.*)?", saved or "")
    if not match:
        return None
    for card in cards:
        if card["id"] == match.group(1):
            return card
    return None


def resolve_audio_card(address: Optional[str], saved: str,
                       sound_root: Path = SOUND_ROOT) -> dict:
    """The live card record for an audio net.

    *address* is the net's address and *saved* the channel it was created with
    (``hw:CARD=<id>``). A card that is gone raises rather than falling back to
    *saved*, which by then may be a different device. *saved* is consulted only
    when the address cannot name one card: it has no serial, or several cards
    share its serial, or it is in neither scheme.
    """
    address = address or ""
    cards = usb_audio_cards(sound_root)

    if address.startswith(PORT_ADDRESS_PREFIX):
        port = address[len(PORT_ADDRESS_PREFIX):]
        on_port = [card for card in cards if card["port_path"] == port]
        if on_port:
            # One USB device can register several cards.
            return _card_for_channel(on_port, saved) or on_port[0]
        ports = sorted({card["port_path"] for card in cards})
        elsewhere = ("sound cards are on USB ports %s" % ", ".join(ports)
                     if ports else "no sound card is on any USB port")
        raise AudioDeviceNotFound(
            "No sound card is on USB port %s; check that the device is plugged "
            "into the port the net was created with (%s)" % (port, elsewhere))

    match = _VISA_ADDRESS.fullmatch(address)
    if match and match.group(3):
        vid, pid, serial = match.group(1).lower(), match.group(2).lower(), match.group(3)
        found = [c for c in cards if (c["vid"], c["pid"], c["serial"]) == (vid, pid, serial)]
        if len(found) == 1:
            return found[0]
        if not found:
            raise AudioDeviceNotFound(
                "No sound card for %s:%s with serial %s; check that it is "
                "plugged in and that its audio interface is enabled"
                % (vid, pid, serial))
        # Several cards on one device: fall through to the saved id.

    saved_card = _card_for_channel(cards, saved)
    if saved_card is not None:
        return saved_card
    raise AudioDeviceNotFound(
        "Sound card %r is not on the box (cards: %s)"
        % (saved, ", ".join(c["id"] for c in cards) or "none"))
