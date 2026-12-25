# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Microphone capture through ``arecord``.

Capture is mono, 48 kHz, signed 16-bit. It goes through ``plughw:`` so ALSA
converts when the device's native format differs (the BRIO's two-microphone
array is the usual case), and the samples come back on stdout as raw PCM so
there is no WAV header to parse and a window can be analysed as soon as it
arrives.

``arecord`` owns the ALSA device while it runs. It is a subprocess, not a
library call, so a wedged driver can be killed from here: every capture has a
watchdog that kills the process shortly after the time it was asked to run.

On a Mac Box the container cannot see the microphone, so the host agent records
and ``lager.hostlink.audio_proxy`` stands in for the ``arecord`` process.
"""

from __future__ import annotations

import math
import os
import subprocess
import threading
import wave
from typing import Iterator, List

import numpy as np

from ...exceptions import AudioBackendError

RATE = 48000
SAMPLE_BYTES = 2
# How far past the requested time a capture may run before it is killed.
WATCHDOG_SLACK_S = 5.0
# Audio thrown away at the start of every capture. A BRIO reads 7-8 dB too loud
# for about the first 100 ms after the device is opened, which inflates short
# measurements and can satisfy wait_for_sound with no sound at all.
SETTLE_S = 0.2
# Microphones that need longer, by USB vendor and product ID. An IPEVO V4K PRO
# opens with a clipped burst, and its level climbs by about 10 dB until 0.5 s.
SETTLE_BY_USB_ID = {("1778", "d00e"): 0.75}


def settle_s(card: dict) -> float:
    """Seconds of audio to discard at the start of a capture from *card*."""
    return SETTLE_BY_USB_ID.get((card.get("vid"), card.get("pid")), SETTLE_S)


def _argv(card_number: int, seconds: int) -> List[str]:
    return [
        "arecord", "-q",
        "-D", "plughw:%d,0" % card_number,
        "-c", "1", "-r", str(RATE), "-f", "S16_LE",
        "-t", "raw", "-d", str(seconds),
    ]


def _spawn(argv: List[str]):
    return subprocess.Popen(
        argv, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def explain(stderr: str, card_id: str) -> str:
    """A user-facing reason for an ``arecord`` failure."""
    text = (stderr or "").strip()
    lowered = text.lower()
    if "busy" in lowered:
        return ("Sound card %s is busy: another process is recording from it "
                "(a second lager audio call, or something on the box using the "
                "microphone)" % card_id)
    if "no such" in lowered:
        # alsa-lib also says this for a card whose nodes it may not open.
        return ("Sound card %s cannot be opened. Check that the device is plugged "
                "in, and run `lager update` if the box has no udev rule for USB "
                "microphones yet" % card_id)
    if "permission denied" in lowered:
        return ("No permission to open sound card %s. The udev rule for the "
                "device has to give the lager group access to its sound "
                "nodes; run `lager update` to deploy it" % card_id)
    if "sample format non available" in lowered or "channels count non available" in lowered \
            or "rate is not accurate" in lowered:
        return "Sound card %s does not support 48 kHz mono capture: %s" % (card_id, text)
    return "arecord failed on sound card %s: %s" % (card_id, text or "no error text")


def windows(card_number: int, card_id: str, total_s: float,
            window_s: float = 0.25, settle: float = SETTLE_S) -> Iterator[np.ndarray]:
    """Yield consecutive ``window_s`` windows of int16 samples for ``total_s``.

    The first ``settle`` seconds of the device's audio are discarded and do not
    count toward ``total_s``. The last window may be short. Closing the
    generator early (the caller found what it was waiting for) stops
    ``arecord`` at once. A capture that yields nothing raises
    ``AudioBackendError`` with the reason.
    """
    if total_s <= 0 or window_s <= 0:
        raise ValueError("total_s and window_s must be positive")
    seconds = max(1, int(math.ceil(total_s + settle)))
    window_bytes = max(SAMPLE_BYTES, int(window_s * RATE) * SAMPLE_BYTES)
    wanted_bytes = int(round(total_s * RATE)) * SAMPLE_BYTES
    settle_bytes = int(round(settle * RATE)) * SAMPLE_BYTES

    try:
        proc = _spawn(_argv(card_number, seconds))
    except FileNotFoundError:
        raise AudioBackendError(
            "arecord is not installed in the box image; run `lager update` "
            "to rebuild it with alsa-utils")

    watchdog = threading.Timer(seconds + WATCHDOG_SLACK_S, proc.kill)
    watchdog.daemon = True
    watchdog.start()
    produced = 0
    try:
        proc.stdout.read(settle_bytes)
        while produced < wanted_bytes:
            want = min(window_bytes, wanted_bytes - produced)
            chunk = proc.stdout.read(want)
            if not chunk:
                break
            # An odd trailing byte cannot be a whole sample.
            chunk = chunk[: len(chunk) - (len(chunk) % SAMPLE_BYTES)]
            if not chunk:
                break
            produced += len(chunk)
            yield np.frombuffer(chunk, dtype="<i2").copy()
    finally:
        watchdog.cancel()
        alive = proc.poll() is None
        if alive:
            proc.kill()
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        stderr = b""
        try:
            stderr = proc.stderr.read() or b""
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                pipe.close()
            except Exception:
                pass

    if produced == 0:
        raise AudioBackendError(explain(stderr.decode("utf-8", "replace"), card_id))


def capture(card_number: int, card_id: str, duration: float,
            settle: float = SETTLE_S) -> np.ndarray:
    """Record *duration* seconds and return the int16 samples."""
    parts = list(windows(card_number, card_id, duration, window_s=1.0, settle=settle))
    if not parts:
        raise AudioBackendError("No audio was captured from sound card %s" % card_id)
    return np.concatenate(parts)


if os.environ.get("LAGER_HOSTLINK") == "1":
    # This container cannot see the microphone; the host agent records.
    from ...hostlink.audio_proxy import argv as _argv, spawn as _spawn  # noqa: F811


def write_wav(path: str, samples: np.ndarray) -> None:
    """Write mono int16 *samples* as a WAV file."""
    with wave.open(path, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(SAMPLE_BYTES)
        out.setframerate(RATE)
        out.writeframes(np.asarray(samples, dtype="<i2").tobytes())
