# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the spectrogram PNG (no hardware, no image library).

The PNG is decoded here, chunk by chunk, so the tests look at the pixels a
viewer would show.
"""

import struct
import zlib

import numpy as np
import pytest

from lager.automation.audio import spectrogram

RATE = 48000


def _tone(freq, amplitude, seconds):
    t = np.arange(int(RATE * seconds)) / RATE
    return np.round(amplitude * 32767 * np.sin(2 * np.pi * freq * t)).astype(np.int16)


def _decode(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, at = {}, 8
    while at < len(png):
        size = struct.unpack(">I", png[at:at + 4])[0]
        kind, data = png[at + 4:at + 8], png[at + 8:at + 8 + size]
        assert struct.unpack(">I", png[at + 8 + size:at + 12 + size])[0] == zlib.crc32(kind + data)
        chunks[kind] = data
        at += 12 + size
    width, height, depth, color = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (depth, color) == (8, 2)
    assert b"IEND" in chunks
    rows = np.frombuffer(zlib.decompress(chunks[b"IDAT"]), np.uint8).reshape(height, 1 + width * 3)
    assert not rows[:, 0].any()  # filter type 0, so the bytes are the pixels
    return rows[:, 1:].reshape(height, width, 3)


def _plot(image):
    """The brightness of the plot area, low frequency first."""
    s = spectrogram
    area = image[s._TOP:s._TOP + s.PLOT_HEIGHT, s._LEFT:s._LEFT + s.PLOT_WIDTH]
    return area[::-1].astype(int).sum(axis=2)


def _row_hz(row, lo, hi):
    return lo + (row + 0.5) * (hi - lo) / spectrogram.PLOT_HEIGHT


def test_a_tone_is_the_brightest_row_at_its_frequency():
    png, axes = spectrogram.render(_tone(6000, 0.1, 2.0), RATE)
    image = _decode(png)
    assert image.shape == (axes["height"], axes["width"], 3)
    assert axes["band_hz"] == [0.0, 24000.0]
    row = int(np.argmax(_plot(image).mean(axis=1)))
    assert _row_hz(row, 0, 24000) == pytest.approx(6000, abs=60)


def test_a_band_fills_the_plot_with_that_band():
    png, axes = spectrogram.render(_tone(200, 0.1, 2.0), RATE, band=(100, 500))
    assert axes["band_hz"] == [100, 500]
    row = int(np.argmax(_plot(_decode(png)).mean(axis=1)))
    assert _row_hz(row, 100, 500) == pytest.approx(200, abs=4)


def test_time_runs_left_to_right():
    clip = np.concatenate([np.zeros(RATE, dtype=np.int16), _tone(6000, 0.1, 1.0)])
    plot = _plot(_decode(spectrogram.render(clip, RATE)[0]))
    line = plot[int(np.argmax(plot.mean(axis=1)))]
    assert line[600:].min() > line[:400].max()


def test_cells_read_a_sine_at_its_rms_level():
    # 6000 Hz falls on the center of a bin, so nothing is lost between two.
    assert spectrogram.cells(_tone(6000, 0.5, 1.0), RATE, 0, 24000).max() == pytest.approx(
        -9.03, abs=0.05)


def test_the_color_scale_spans_80_db_down_from_the_loudest_cell():
    # -23 dBFS RMS rounds up to -20.
    assert spectrogram.render(_tone(6000, 0.1, 1.0), RATE)[1]["scale_dbfs"] == [-100.0, -20.0]


def test_silence_draws_an_even_plot():
    plot = _plot(_decode(spectrogram.render(np.zeros(RATE, dtype=np.int16), RATE)[0]))
    assert plot.min() == plot.max()


@pytest.mark.parametrize("seconds, band", [(0.1, None), (0.1, (100, 110)), (30.0, (0, 1)),
                                           (0.33, (23999.5, 24000.0)), (7.7, (0.1, 24000.0))])
def test_every_accepted_duration_and_band_draws(seconds, band):
    _decode(spectrogram.render(_tone(200, 0.1, seconds), RATE, band)[0])


def test_ticks_are_round_values_inside_the_range():
    assert spectrogram._ticks(0, 24000, 10) == [0, 5000, 10000, 15000, 20000]
    assert spectrogram._ticks(150, 300, 10) == [160, 180, 200, 220, 240, 260, 280, 300]


def test_a_clip_too_short_is_refused():
    with pytest.raises(ValueError, match="too short"):
        spectrogram.render(np.zeros(100, dtype=np.int16), RATE)
