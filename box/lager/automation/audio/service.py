# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Audio measurements: the one implementation behind the Python API, the
``lager audio`` command and the ``/net/command`` handler.

Every function takes the net's saved record (``address`` and ``pin``) and
resolves the sound card from it on each call, because an ALSA card number can
change between calls (see ``audio_id``).

A *detection level* is the band level when a band is given and the overall RMS
level when not. "Sound" is a detection level above a threshold, which is
either absolute (``threshold_dbfs``) or a margin over a baseline measured with
the device idle (``baseline_dbfs`` + ``margin_db``). There is no default
threshold, because the right one depends on the bench's noise floor.
"""

from __future__ import annotations

import os
import time
from typing import Optional, Tuple

from . import analysis, capture, spectrogram as spectrogram_image
from .audio_id import AudioDeviceNotFound, resolve_audio_card

MIN_DURATION_S = 0.1
MAX_LEVEL_S = 60.0
MAX_RECORD_S = 30.0
DEFAULT_MARGIN_DB = 10.0
DEFAULT_WINDOW_S = 0.25
MAX_PEAKS = 100

Band = Optional[Tuple[float, float]]


def _card(net_config: dict) -> dict:
    if os.environ.get("LAGER_HOSTLINK") == "1":
        # This container has no sound cards; the host agent finds the device.
        from ...hostlink import audio_proxy
        return audio_proxy.card(net_config)
    try:
        return resolve_audio_card(net_config.get("address"), str(net_config.get("pin") or ""))
    except AudioDeviceNotFound as e:
        from ...exceptions import AudioBackendError
        raise AudioBackendError(str(e))


def _duration(value, maximum: float, what: str = "duration") -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number of seconds, got %r" % (what, value))
    if not (MIN_DURATION_S <= seconds <= maximum):
        raise ValueError("%s must be between %g and %g seconds, got %g"
                         % (what, MIN_DURATION_S, maximum, seconds))
    return seconds


def _band(band) -> Band:
    if band is None:
        return None
    try:
        lo, hi = float(band[0]), float(band[1])
    except (TypeError, ValueError, IndexError):
        raise ValueError("band must be (low_hz, high_hz), got %r" % (band,))
    if lo < 0 or hi <= lo:
        raise ValueError("band must satisfy 0 <= low < high, got (%g, %g)" % (lo, hi))
    if hi > capture.RATE / 2:
        raise ValueError("band high edge %g Hz is above the %g Hz Nyquist limit"
                         % (hi, capture.RATE / 2))
    return lo, hi


def detection_level(samples, band: Band) -> float:
    if band is None:
        return analysis.rms_dbfs(samples)
    return analysis.band_dbfs(samples, capture.RATE, band[0], band[1])


def resolve_threshold(threshold_dbfs=None, baseline_dbfs=None, margin_db=None) -> float:
    """The absolute threshold in dBFS, from either way of stating it."""
    if threshold_dbfs is not None:
        if baseline_dbfs is not None or margin_db is not None:
            raise ValueError("give threshold_dbfs, or baseline_dbfs with margin_db, not both")
        return float(threshold_dbfs)
    if baseline_dbfs is None:
        raise ValueError(
            "no threshold: pass threshold_dbfs, or baseline_dbfs (from "
            "noise_floor() with the device idle) and optionally margin_db")
    margin = DEFAULT_MARGIN_DB if margin_db is None else float(margin_db)
    return float(baseline_dbfs) + margin


def _r(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 2)


def measure(samples, band: Band) -> dict:
    result = {
        "rms_dbfs": _r(analysis.rms_dbfs(samples)),
        "peak_dbfs": _r(analysis.peak_dbfs(samples)),
        "dominant_hz": _r(analysis.dominant_frequency(samples, capture.RATE, band)),
    }
    if band is not None:
        result["band_hz"] = [band[0], band[1]]
        result["band_dbfs"] = _r(analysis.band_dbfs(samples, capture.RATE, band[0], band[1]))
    return result


def level(net_config: dict, duration=1.0, band=None) -> dict:
    """Capture *duration* seconds and report the levels."""
    seconds = _duration(duration, MAX_LEVEL_S)
    band = _band(band)
    card = _card(net_config)
    samples = capture.capture(card["card"], card["id"], seconds, capture.settle_s(card))
    result = measure(samples, band)
    result.update({
        "duration_s": round(len(samples) / capture.RATE, 3),
        "sample_rate": capture.RATE,
        "card": card["id"],
    })
    return result


def noise_floor(net_config: dict, duration=1.0, band=None) -> dict:
    """The detection level with the device idle, for use as a baseline."""
    seconds = _duration(duration, MAX_LEVEL_S)
    band = _band(band)
    card = _card(net_config)
    samples = capture.capture(card["card"], card["id"], seconds, capture.settle_s(card))
    return {
        "level_dbfs": _r(detection_level(samples, band)),
        "band_hz": list(band) if band else None,
        "duration_s": round(len(samples) / capture.RATE, 3),
        "card": card["id"],
    }


def detect(net_config: dict, duration=1.0, band=None, threshold_dbfs=None,
           baseline_dbfs=None, margin_db=None) -> dict:
    """Is the detection level over the threshold for a *duration* capture?"""
    threshold = resolve_threshold(threshold_dbfs, baseline_dbfs, margin_db)
    seconds = _duration(duration, MAX_LEVEL_S)
    band = _band(band)
    card = _card(net_config)
    samples = capture.capture(card["card"], card["id"], seconds, capture.settle_s(card))
    measured = detection_level(samples, band)
    return {
        "present": bool(measured > threshold),
        "level_dbfs": _r(measured),
        "threshold_dbfs": _r(threshold),
        "band_hz": list(band) if band else None,
        "dominant_hz": _r(analysis.dominant_frequency(samples, capture.RATE, band)),
        "duration_s": round(len(samples) / capture.RATE, 3),
        "card": card["id"],
    }


def _wait(net_config: dict, timeout, band, threshold: float, want_sound: bool,
          window_s: float) -> dict:
    seconds = _duration(timeout, MAX_LEVEL_S, "timeout")
    band = _band(band)
    card = _card(net_config)
    started = time.monotonic()
    elapsed = 0.0
    last = None
    stream = capture.windows(card["card"], card["id"], seconds, window_s,
                             capture.settle_s(card))
    try:
        for window in stream:
            measured = detection_level(window, band)
            last = measured
            if (measured > threshold) == want_sound:
                return {
                    "met": True,
                    # The audio clock, not wall time: capture start-up and
                    # scheduling delays do not count against the device.
                    "after_s": round(elapsed, 3),
                    "level_dbfs": _r(measured),
                    "threshold_dbfs": _r(threshold),
                    "card": card["id"],
                }
            elapsed += len(window) / capture.RATE
    finally:
        stream.close()
    return {
        "met": False,
        "after_s": None,
        "level_dbfs": _r(last),
        "threshold_dbfs": _r(threshold),
        "waited_s": round(time.monotonic() - started, 3),
        "card": card["id"],
    }


def wait_for_sound(net_config: dict, timeout=5.0, band=None, threshold_dbfs=None,
                   baseline_dbfs=None, margin_db=None, window_s=DEFAULT_WINDOW_S) -> dict:
    """Listen until a window's level exceeds the threshold, or *timeout*."""
    threshold = resolve_threshold(threshold_dbfs, baseline_dbfs, margin_db)
    return _wait(net_config, timeout, band, threshold, True, window_s)


def wait_for_silence(net_config: dict, timeout=5.0, band=None, threshold_dbfs=None,
                     baseline_dbfs=None, margin_db=None, window_s=DEFAULT_WINDOW_S) -> dict:
    """Listen until a window's level is at or under the threshold, or *timeout*."""
    threshold = resolve_threshold(threshold_dbfs, baseline_dbfs, margin_db)
    return _wait(net_config, timeout, band, threshold, False, window_s)


def spectrum(net_config: dict, duration=3.0, band=None, peaks=10) -> dict:
    """The strongest tones in *duration* seconds, strongest first."""
    seconds = _duration(duration, MAX_LEVEL_S)
    band = _band(band)
    if isinstance(peaks, bool) or not isinstance(peaks, int) or not 1 <= peaks <= MAX_PEAKS:
        raise ValueError("peaks must be a whole number from 1 to %d, got %r" % (MAX_PEAKS, peaks))
    card = _card(net_config)
    samples = capture.capture(card["card"], card["id"], seconds, capture.settle_s(card))
    found, resolution = analysis.spectrum_peaks(samples, capture.RATE, band, peaks)
    return {
        "peaks": [{key: _r(value) for key, value in peak.items()} for peak in found],
        "rms_dbfs": _r(analysis.rms_dbfs(samples)),
        "band_hz": list(band) if band else None,
        "resolution_hz": _r(resolution),
        "duration_s": round(len(samples) / capture.RATE, 3),
        "sample_rate": capture.RATE,
        "card": card["id"],
    }


def spectrogram(net_config: dict, duration=3.0, band=None) -> dict:
    """Capture *duration* seconds and draw them. ``png`` holds the image's bytes."""
    seconds = _duration(duration, MAX_RECORD_S)
    band = _band(band)
    card = _card(net_config)
    samples = capture.capture(card["card"], card["id"], seconds, capture.settle_s(card))
    png, axes = spectrogram_image.render(samples, capture.RATE, band)
    return {
        "png": png,
        **axes,
        "duration_s": round(len(samples) / capture.RATE, 3),
        "card": card["id"],
    }


def record(net_config: dict, duration=3.0, path: Optional[str] = None) -> dict:
    """Capture *duration* seconds to a WAV file.

    Returns the samples too, so the caller can analyse or return the clip.
    Without *path* the caller decides where the file goes; this function does
    not write one.
    """
    seconds = _duration(duration, MAX_RECORD_S)
    card = _card(net_config)
    samples = capture.capture(card["card"], card["id"], seconds, capture.settle_s(card))
    if path:
        capture.write_wav(path, samples)
    return {
        "path": path,
        "samples": samples,
        "sample_rate": capture.RATE,
        "duration_s": round(len(samples) / capture.RATE, 3),
        "card": card["id"],
    }
