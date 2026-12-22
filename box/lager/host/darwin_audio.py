# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Microphones for a macOS host agent, through PortAudio (``sounddevice``).

On a Linux Box an audio net's microphone is an ALSA card, found again from the
net's address in sysfs (``lager.automation.audio.audio_id``) and recorded with
``arecord`` in the container. A Mac has neither, and its container cannot see
the device, so the agent records and the container reads the samples from it
(``lager.host.audio_rpc``). The samples are the same: mono, 48 kHz, S16_LE.

A net stores the same address on both:

    USB0::0x<vid>::0x<pid>::<serial>::INSTR  # a device with a serial
    usb-port:<port path>                     # the Linux name of its USB port

PortAudio knows a microphone only by name, so the address picks the USB device
and the device's product name picks the microphone. Two microphones with one
name cannot be told apart, and are refused.

macOS gives a process without microphone permission silence rather than an
error. A capture whose first half second is all zeros is therefore reported as
such: a working microphone never reads exact zero for that long.
"""
from __future__ import annotations

import logging
import re
import threading

from lager.automation.audio.audio_id import GENERIC_MICROPHONE_NAME

from .darwin_scan import sysfs_name

logger = logging.getLogger(__name__)

RATE = 48000
SAMPLE_BYTES = 2
# How much all-zero audio at the start means the microphone is giving nothing.
SILENCE_CHECK_BYTES = RATE // 2 * SAMPLE_BYTES
# How far past the requested time a capture, or a read of it, may run.
GRACE_S = 5.0

NO_SOUND = (
    "The microphone %s returned only silence. Allow the Lager host agent to use "
    "the microphone (System Settings > Privacy & Security > Microphone), and "
    "check that the microphone is not muted")

_VISA = re.compile(r"USB0::0x([0-9a-f]{4})::0x([0-9a-f]{4})::([^:]*)::INSTR", re.IGNORECASE)
_PORT_PREFIX = "usb-port:"

_lock = threading.Lock()
_open_streams = 0


class MicrophoneError(RuntimeError):
    """A message written for the user."""


def _sounddevice():
    try:
        import sounddevice
    except (ImportError, OSError) as exc:  # OSError: PortAudio did not load
        raise MicrophoneError(
            "Microphone support is not installed in the Lager host agent; run "
            "`lager install` again") from exc
    return sounddevice


def _inputs():
    """PortAudio's input devices as ``{"index", "name"}``."""
    sd = _sounddevice()
    with _lock:
        # PortAudio lists the devices once, when it starts. Start it again to
        # see one plugged in since -- never under a running capture.
        if _open_streams == 0:
            sd._terminate()
            sd._initialize()
        return [{"index": index, "name": str(device["name"])}
                for index, device in enumerate(sd.query_devices())
                if device["max_input_channels"] > 0]


def _usb_devices():
    from .darwin_usb import enumerate_usb_devices

    return enumerate_usb_devices()


def _port_path(device):
    try:
        return sysfs_name(int(device["sysfs_name"], 16))
    except (TypeError, ValueError):
        return None


def _same_name(a, b) -> bool:
    return bool(a) and bool(b) and " ".join(a.split()).lower() == " ".join(b.split()).lower()


def card_id(product) -> str:
    """The ALSA-style card ID a Linux Box gives this device ("BRIO").

    A Mac has no card IDs. Using the same string keeps an audio net's saved
    channel, and ``lager nets add``, the same on both.
    """
    words = [w for w in (product or "").split() if w[0].isalnum()]
    word = re.sub(r"[^A-Za-z0-9_]", "", words[-1]) if words else ""
    if word[:1].isdigit():
        # Linux then puts the name's first letter in front, or a D: a miniDSP
        # "Umik-1  Gain: 18dB" is U18dB.
        first = product.strip()[0]
        word = (first if first.isalpha() else "D") + word
    return word[:15] or "USB"


def resolve(address, usb_devices=None, inputs=None):
    """The microphone an audio net's address names.

    ``{"card": <PortAudio index>, "id": <name>, "vid": ..., "pid": ...}``
    """
    usb = (usb_devices or _usb_devices)()
    address = address or ""
    visa = _VISA.fullmatch(address)
    if address.startswith(_PORT_PREFIX):
        port = address[len(_PORT_PREFIX):]
        matches = [d for d in usb if _port_path(d) == port]
    elif visa:
        vid, pid, serial = visa.group(1).lower(), visa.group(2).lower(), visa.group(3)
        matches = [d for d in usb if d["vid"] == vid and d["pid"] == pid
                   and (not serial or d["serial"] == serial)]
    else:
        raise MicrophoneError(
            "A microphone on a Mac is found by the net's USB address, not by %r; "
            "use the address `lager instruments` shows" % address)
    if not matches:
        raise MicrophoneError("No USB device matches %s; check that it is plugged in" % address)
    if len(matches) > 1:
        raise MicrophoneError("%d USB devices match %s" % (len(matches), address))

    product = matches[0].get("product")
    microphones = [m for m in (inputs or _inputs)() if _same_name(m["name"], product)]
    if not microphones:
        raise MicrophoneError("macOS lists no microphone for %s (%s)" % (product, address))
    if len(microphones) > 1:
        raise MicrophoneError(
            "%d microphones are called %s; a Mac Box cannot tell them apart, so "
            "unplug all but one" % (len(microphones), product))
    return {"card": microphones[0]["index"], "id": microphones[0]["name"],
            "vid": matches[0]["vid"], "pid": matches[0]["pid"]}


def instruments(supported, usb_devices, inputs=None):
    """``lager instruments`` entries for the USB devices that have a microphone.

    ``supported`` is the scanner's ``SUPPORTED_USB``, which names the cameras
    it knows. Any other device is listed as a Linux Box lists a microphone
    without a camera; a Mac does not tell the two apart.
    """
    models = {(meta["vid"].lower(), meta["pid"].lower()): name
              for name, meta in supported.items() if "audio" in meta["net_type"]}
    if not usb_devices:
        return []
    try:
        microphones = (inputs or _inputs)()
    except Exception as exc:  # noqa: BLE001 - the rest of the listing still stands
        logger.warning("Could not list microphones: %s", exc)
        return []
    present = [d for d in usb_devices
               if any(_same_name(m["name"], d.get("product")) for m in microphones)]
    found = []
    for device in present:
        vid, pid, serial = device["vid"], device["pid"], device.get("serial")
        port = _port_path(device)
        alike = [d for d in present
                 if (d["vid"], d["pid"], d.get("serial")) == (vid, pid, serial)]
        if serial and len(alike) == 1:
            address = "USB0::0x%s::0x%s::%s::INSTR" % (vid.upper(), pid.upper(), serial)
        else:
            address = _PORT_PREFIX + str(port)
        found.append({
            "name": models.get((vid, pid), GENERIC_MICROPHONE_NAME),
            "vid": vid,
            "pid": pid,
            "serial": serial,
            "product": device.get("product"),
            "port_path": port,
            "address": address,
            "net_type": ["audio"],
            "channels": {"audio": ["hw:CARD=" + card_id(device.get("product"))]},
        })
    return found


class Capture:
    """One recording of ``seconds`` seconds, read in pieces as it arrives."""

    def __init__(self, card, name, seconds):
        global _open_streams
        sd = _sounddevice()
        self._name = name
        self._wanted = int(seconds * RATE) * SAMPLE_BYTES
        self._buffer = bytearray()
        self._received = 0
        self._heard = False
        self._closed = False
        self._ready = threading.Condition()
        try:
            self._stream = sd.RawInputStream(
                samplerate=RATE, channels=1, dtype="int16", device=card,
                callback=self._on_audio)
            self._stream.start()
        except Exception as exc:
            raise MicrophoneError("Could not record from %s: %s" % (name, exc)) from exc
        with _lock:
            _open_streams += 1
        # The microphone is released even if nobody comes back to close this.
        self._expiry = threading.Timer(seconds + GRACE_S, self.close)
        self._expiry.daemon = True
        self._expiry.start()
        self.expires_in = seconds + GRACE_S

    def _on_audio(self, data, frames, time_info, status):
        with self._ready:
            chunk = bytes(data)[: max(0, self._wanted - self._received)]
            self._received += len(chunk)
            self._buffer += chunk
            self._heard = self._heard or any(chunk)
            self._ready.notify_all()

    def read(self, size) -> bytes:
        """The next ``size`` bytes; fewer, or none, once the recording ends."""
        def enough():
            if self._closed or self._received >= self._wanted:
                return True
            # Hold the first audio back until it is known not to be silence.
            if not self._heard and self._received < min(SILENCE_CHECK_BYTES, self._wanted):
                return False
            return len(self._buffer) >= size

        with self._ready:
            if not self._ready.wait_for(enough, timeout=self.expires_in):
                raise MicrophoneError("The microphone %s stopped sending audio" % self._name)
            if not self._heard and self._received:
                raise MicrophoneError(NO_SOUND % self._name)
            piece = bytes(self._buffer[:size])
            del self._buffer[:size]
            return piece

    def close(self) -> None:
        global _open_streams
        with self._ready:
            if self._closed:
                return
            self._closed = True
            self._ready.notify_all()
        self._expiry.cancel()
        try:
            self._stream.abort()
            self._stream.close()
        except Exception:  # noqa: BLE001 - the device may be gone
            logger.warning("Could not close the stream from %s", self._name, exc_info=True)
        with _lock:
            _open_streams -= 1

    @property
    def closed(self) -> bool:
        return self._closed
