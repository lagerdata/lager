# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the audio level and spectrum maths (no hardware).

Uses synthesized signals with known answers: a sine of known amplitude has a
known RMS, and a tone's energy has to land in its own band and not elsewhere.
"""

import numpy as np
import pytest

from lager.automation.audio import analysis

RATE = 48000


def _sine(freq, amplitude=0.5, seconds=1.0):
    t = np.arange(int(RATE * seconds)) / RATE
    return np.round(amplitude * 32767 * np.sin(2 * np.pi * freq * t)).astype(np.int16)


def test_full_scale_sine_reads_minus_3_dbfs_rms():
    assert analysis.rms_dbfs(_sine(1000, amplitude=1.0)) == pytest.approx(-3.01, abs=0.05)


def test_half_scale_sine_peak_is_minus_6_dbfs():
    assert analysis.peak_dbfs(_sine(1000, amplitude=0.5)) == pytest.approx(-6.02, abs=0.05)


def test_silence_and_empty_clip_read_the_floor_not_minus_inf():
    assert analysis.rms_dbfs(np.zeros(RATE, dtype=np.int16)) == analysis.FLOOR_DBFS
    assert analysis.rms_dbfs(np.zeros(0, dtype=np.int16)) == analysis.FLOOR_DBFS
    assert analysis.peak_dbfs(np.zeros(0, dtype=np.int16)) == analysis.FLOOR_DBFS


def test_band_level_of_an_in_band_tone_matches_its_rms():
    tone = _sine(200, amplitude=0.5)
    in_band = analysis.band_dbfs(tone, RATE, 150, 250)
    assert in_band == pytest.approx(analysis.rms_dbfs(tone), abs=0.5)


def test_band_level_of_an_out_of_band_tone_is_far_below():
    tone = _sine(200, amplitude=0.5)
    assert analysis.band_dbfs(tone, RATE, 1000, 2000) < analysis.rms_dbfs(tone) - 50


def test_band_separates_a_motor_tone_from_louder_broadband_noise():
    rng = np.random.default_rng(1)
    noise = (rng.standard_normal(RATE) * 0.05 * 32767).astype(np.int16)
    mixed = (noise.astype(np.int32) + _sine(200, amplitude=0.02)).clip(-32768, 32767).astype(np.int16)
    # Overall level barely moves, but the 150-250 Hz band clearly does.
    assert analysis.rms_dbfs(mixed) - analysis.rms_dbfs(noise) < 1.5
    assert analysis.band_dbfs(mixed, RATE, 150, 250) - analysis.band_dbfs(noise, RATE, 150, 250) > 10


@pytest.mark.parametrize("freq", [120, 200, 440, 1000])
def test_dominant_frequency_finds_the_tone(freq):
    assert analysis.dominant_frequency(_sine(freq), RATE) == pytest.approx(freq, abs=2)


def test_dominant_frequency_respects_the_band():
    both = (_sine(200, 0.3).astype(np.int32) + _sine(1000, 0.5)).astype(np.int16)
    assert analysis.dominant_frequency(both, RATE) == pytest.approx(1000, abs=2)
    assert analysis.dominant_frequency(both, RATE, band=(100, 300)) == pytest.approx(200, abs=2)


def test_dominant_frequency_is_none_for_silence_and_short_clips():
    assert analysis.dominant_frequency(np.zeros(RATE, dtype=np.int16), RATE) is None
    assert analysis.dominant_frequency(np.zeros(1, dtype=np.int16), RATE) is None


def test_dc_offset_is_not_a_frequency():
    assert analysis.dominant_frequency(np.full(RATE, 5000, dtype=np.int16), RATE) is None


@pytest.mark.parametrize("lo, hi", [(-1, 100), (300, 300), (500, 100)])
def test_a_bad_band_is_refused(lo, hi):
    with pytest.raises(ValueError):
        analysis.band_dbfs(_sine(200), RATE, lo, hi)


# ---- spectrum peaks ------------------------------------------------------

def _noise(seconds, sigma=0.002, seed=1):
    return np.random.default_rng(seed).normal(0, sigma, int(RATE * seconds))


def _tone(freq, amplitude, seconds):
    return amplitude * np.sin(2 * np.pi * freq * np.arange(int(RATE * seconds)) / RATE)


def test_peaks_are_the_tones_with_their_rms_levels_strongest_first():
    clip = _noise(3) + _tone(120, 0.02, 3) + _tone(1000.4, 0.1, 3) + _tone(2300, 0.01, 3)
    peaks, width = analysis.spectrum_peaks(clip, RATE)
    assert width == 1.0
    assert [p["hz"] for p in peaks] == pytest.approx([1000.4, 120, 2300], abs=0.1)
    # A sine of amplitude a has an RMS of a / sqrt(2).
    assert [p["dbfs"] for p in peaks] == pytest.approx([-23.01, -36.99, -43.01], abs=0.3)
    assert all(p["over_noise_db"] > 30 for p in peaks)


def test_peaks_keep_to_the_band_and_the_count():
    clip = _noise(3) + _tone(120, 0.02, 3) + _tone(1000, 0.1, 3) + _tone(2300, 0.01, 3)
    in_band, _ = analysis.spectrum_peaks(clip, RATE, band=(50, 500))
    assert [p["hz"] for p in in_band] == pytest.approx([120], abs=0.1)
    one, _ = analysis.spectrum_peaks(clip, RATE, count=1)
    assert [p["hz"] for p in one] == pytest.approx([1000], abs=0.1)


@pytest.mark.parametrize("seconds", [0.1, 1.0, 2.0, 5.0])
def test_noise_alone_has_no_peaks(seconds):
    for seed in range(5):
        assert analysis.spectrum_peaks(_noise(seconds, seed=seed), RATE)[0] == []


def test_a_quiet_tone_is_found_beside_loud_low_frequency_rumble():
    rumble = np.cumsum(_noise(3, sigma=1e-4))
    peaks, _ = analysis.spectrum_peaks(rumble + _tone(4000, 0.0005, 3), RATE, band=(1000, 8000))
    assert [p["hz"] for p in peaks] == pytest.approx([4000], abs=0.1)


def test_silence_and_a_clip_too_short_have_no_peaks():
    assert analysis.spectrum_peaks(np.zeros(RATE, dtype=np.int16), RATE) == ([], 1.0)
    assert analysis.spectrum_peaks(np.zeros(3, dtype=np.int16), RATE) == ([], None)
