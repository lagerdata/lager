# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Level and spectrum measurements on mono audio. numpy only, no I/O.

Levels are dBFS against int16 full scale: samples are divided by 32768, so a
full-scale square wave reads 0 dBFS RMS and a full-scale sine reads about
-3.01 dBFS RMS. Silence (and an empty clip) reads ``FLOOR_DBFS`` rather than
-inf, so a result can always be compared and serialized.

Band levels are the power inside ``[lo_hz, hi_hz]`` from a Hann-windowed FFT,
scaled so that a sine inside the band reads the same as its RMS level. They
are the useful number for a vibration motor, whose hum sits in a narrow band
well below the room noise's total energy.
"""

from __future__ import annotations

from typing import Optional, Tuple

import numpy as np

FLOOR_DBFS = -120.0
_FULL_SCALE = 32768.0


def to_float(samples) -> np.ndarray:
    """int16 (or float) samples as float64 in [-1, 1)."""
    arr = np.asarray(samples)
    if arr.dtype.kind in "iu":
        return arr.astype(np.float64) / _FULL_SCALE
    return arr.astype(np.float64)


def _to_db(power: float) -> float:
    if not np.isfinite(power) or power <= 0.0:
        return FLOOR_DBFS
    return max(FLOOR_DBFS, float(10.0 * np.log10(power)))


def rms_dbfs(samples) -> float:
    x = to_float(samples)
    if x.size == 0:
        return FLOOR_DBFS
    return _to_db(float(np.mean(x * x)))


def peak_dbfs(samples) -> float:
    x = to_float(samples)
    if x.size == 0:
        return FLOOR_DBFS
    return _to_db(float(np.max(np.abs(x))) ** 2)


def _spectrum(samples, rate: int) -> Tuple[np.ndarray, np.ndarray]:
    """(frequencies, power per bin) with the power scaled to mean-square units.

    Summing the bins of a band gives the mean-square signal inside it, so
    ``10*log10`` of that sum is directly comparable with ``rms_dbfs``.
    """
    x = to_float(samples)
    n = x.size
    if n < 2:
        return np.zeros(0), np.zeros(0)
    x = x - np.mean(x)
    window = np.hanning(n)
    spec = np.fft.rfft(x * window)
    # Window-power normalisation: sum(w^2) makes a white signal's per-bin
    # power add up to its mean-square value (Parseval).
    power = (np.abs(spec) ** 2) / (n * np.sum(window ** 2))
    power[1:] *= 2.0  # one-sided spectrum; DC has no mirror image
    if n % 2 == 0:
        power[-1] /= 2.0  # nor does the Nyquist bin
    freqs = np.fft.rfftfreq(n, d=1.0 / rate)
    return freqs, power


def band_dbfs(samples, rate: int, lo_hz: float, hi_hz: float) -> float:
    """Level of the signal inside ``[lo_hz, hi_hz]``, in dBFS."""
    if lo_hz < 0 or hi_hz <= lo_hz:
        raise ValueError("band must satisfy 0 <= lo < hi, got (%r, %r)" % (lo_hz, hi_hz))
    freqs, power = _spectrum(samples, rate)
    if freqs.size == 0:
        return FLOOR_DBFS
    mask = (freqs >= lo_hz) & (freqs <= hi_hz)
    return _to_db(float(np.sum(power[mask])))


def dominant_frequency(samples, rate: int,
                       band: Optional[Tuple[float, float]] = None) -> Optional[float]:
    """The frequency of the strongest bin, inside *band* if given.

    ``None`` for a clip too short to analyse or a band with no bins. A
    perfectly silent clip also returns ``None``: its "strongest" bin is noise
    in the arithmetic, not a frequency.
    """
    freqs, power = _spectrum(samples, rate)
    if freqs.size == 0:
        return None
    if band is not None:
        mask = (freqs >= band[0]) & (freqs <= band[1])
        if not mask.any():
            return None
        freqs, power = freqs[mask], power[mask]
    # DC is not a vibration frequency, and the mean is already removed.
    if freqs[0] == 0.0:
        freqs, power = freqs[1:], power[1:]
        if freqs.size == 0:
            return None
    if float(np.max(power)) <= 0.0:
        return None
    return float(freqs[int(np.argmax(power))])
