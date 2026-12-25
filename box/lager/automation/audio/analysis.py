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

from typing import List, Optional, Tuple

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


# How far a peak has to stand over the noise around it. In white noise alone, the
# strongest of the 24000 bins is up to 14 dB over the median for one segment, and
# up to 9 dB for the average of three (99th percentiles), which takes 2 seconds.
PEAK_MARGIN_DB = 10.0
SHORT_CLIP_MARGIN_DB = 15.0
_AVERAGED_SEGMENTS = 3
# One second gives 1 Hz bins; a longer clip is averaged, which steadies the noise.
_SEGMENT_S = 1.0
# A Hann-windowed sine spreads over its own bin and two on each side.
_LOBE_BINS = 2
_NOISE_BLOCK_BINS = 64


def _averaged_spectrum(samples, rate: int) -> Tuple[np.ndarray, np.ndarray, int]:
    """``_spectrum`` averaged over half-overlapping segments of ``_SEGMENT_S``,
    and the number of segments."""
    x = to_float(samples)
    n = min(x.size, int(rate * _SEGMENT_S))
    if n < 2:
        return np.zeros(0), np.zeros(0), 0
    starts = range(0, x.size - n + 1, max(1, n // 2))
    freqs, total = _spectrum(x[:n], rate)
    for start in starts[1:]:
        total = total + _spectrum(x[start:start + n], rate)[1]
    return freqs, total / len(starts), len(starts)


def _noise_around(power: np.ndarray) -> np.ndarray:
    """Noise power per bin: the medians of blocks of bins, joined up in dB.

    A median ignores the few bins of a tone, and following the frequency keeps
    a room's low-frequency rumble from hiding or faking peaks higher up.
    """
    blocks = np.array_split(np.arange(power.size), max(1, power.size // _NOISE_BLOCK_BINS))
    centers = [float(np.mean(block)) for block in blocks]
    medians = [float(np.median(power[block])) for block in blocks]
    log_medians = np.log10(np.maximum(medians, 1e-20))
    return 10.0 ** np.interp(np.arange(power.size), centers, log_medians)


def spectrum_peaks(samples, rate: int, band: Optional[Tuple[float, float]] = None,
                   count: int = 10) -> Tuple[List[dict], Optional[float]]:
    """(the *count* strongest tones, strongest first; the bin width in Hz).

    Each tone has ``hz``, ``dbfs`` (its RMS level, as ``rms_dbfs`` would read
    it alone) and ``over_noise_db`` (its bin over the noise bins around it).
    The bin width is ``None`` for a clip too short to analyse.
    """
    freqs, power, segments = _averaged_spectrum(samples, rate)
    if freqs.size < 2 * _LOBE_BINS + 1:
        return [], None
    width = float(freqs[1])
    ratio = power / _noise_around(power)

    # The largest bin of its lobe. The bins next to DC hold the removed mean.
    candidate = np.zeros(power.size, dtype=bool)
    inner = slice(_LOBE_BINS, power.size - _LOBE_BINS)
    candidate[inner] = True
    for offset in range(1, _LOBE_BINS + 1):
        candidate[inner] &= power[inner] > power[_LOBE_BINS - offset:power.size - _LOBE_BINS - offset]
        candidate[inner] &= (power[inner]
                             >= power[_LOBE_BINS + offset:power.size - _LOBE_BINS + offset])
    margin_db = PEAK_MARGIN_DB if segments >= _AVERAGED_SEGMENTS else SHORT_CLIP_MARGIN_DB
    candidate &= ratio >= 10.0 ** (margin_db / 10.0)
    if band is not None:
        candidate &= (freqs >= band[0]) & (freqs <= band[1])

    peaks = []
    for i in np.flatnonzero(candidate):
        lobe = slice(i - _LOBE_BINS, i + _LOBE_BINS + 1)
        level = _to_db(float(np.sum(power[lobe])))
        if level <= FLOOR_DBFS:
            continue
        # The power-weighted center of the lobe places a tone between bins.
        hz = float(np.sum(freqs[lobe] * power[lobe]) / np.sum(power[lobe]))
        peaks.append({"hz": hz, "dbfs": level, "over_noise_db": _to_db(float(ratio[i]))})
    peaks.sort(key=lambda peak: peak["dbfs"], reverse=True)
    return peaks[:count], width
