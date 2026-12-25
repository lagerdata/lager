# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Draw a clip's spectrogram as a PNG: time across, frequency up, level as color.

numpy and zlib only, so it needs no image library and no font: the axis labels
use the small bitmap font below. The colors span ``RANGE_DB`` down from the
loudest cell, rounded up to 10 dB, and the scale on the right gives the levels.
"""

from __future__ import annotations

import struct
import zlib
from typing import List, Optional, Tuple

import numpy as np

from .analysis import FLOOR_DBFS, to_float

RANGE_DB = 80.0
PLOT_WIDTH = 1000
PLOT_HEIGHT = 500
_LEFT, _RIGHT, _TOP, _BOTTOM = 90, 130, 40, 50
_SCALE_WIDTH = 20
_BATCH = 256

# Dark to bright with steadily rising lightness (the anchors of "inferno").
_COLORS = np.array([(0, 0, 4), (40, 11, 84), (101, 21, 110), (159, 42, 99), (212, 72, 66),
                    (245, 125, 21), (250, 193, 39), (252, 255, 164)], dtype=np.float64)

# 5x7 glyphs, one number per row, the most significant of 5 bits on the left.
_GLYPHS = {
    "0": (14, 17, 19, 21, 25, 17, 14), "1": (4, 12, 4, 4, 4, 4, 14),
    "2": (14, 17, 1, 2, 4, 8, 31), "3": (31, 2, 4, 2, 1, 17, 14),
    "4": (2, 6, 10, 18, 31, 2, 2), "5": (31, 16, 30, 1, 1, 17, 14),
    "6": (6, 8, 16, 30, 17, 17, 14), "7": (31, 1, 2, 4, 8, 8, 8),
    "8": (14, 17, 17, 14, 17, 17, 14), "9": (14, 17, 17, 15, 1, 2, 12),
    ".": (0, 0, 0, 0, 0, 12, 12), "-": (0, 0, 0, 31, 0, 0, 0), " ": (0,) * 7,
    "H": (17, 17, 17, 31, 17, 17, 17), "z": (0, 0, 31, 2, 4, 8, 31),
    "d": (1, 1, 13, 19, 17, 17, 15), "B": (30, 17, 17, 30, 17, 17, 30),
    "F": (31, 16, 16, 30, 16, 16, 16), "S": (15, 16, 16, 14, 1, 1, 30),
    "s": (0, 0, 14, 16, 14, 1, 30),
}
_TEXT_SCALE = 2
_CHAR_WIDTH = 6 * _TEXT_SCALE
_CHAR_HEIGHT = 7 * _TEXT_SCALE


def _window_size(n: int, rate: int, span_hz: float) -> int:
    """Samples per column: longer for a narrow band, which needs finer bins."""
    size = 2048
    while size < 16384 and rate / size > span_hz / 256:
        size *= 2
    while size > max(256, n // 4):
        size //= 2
    return min(size, n)


def cells(samples, rate: int, lo_hz: float, hi_hz: float) -> np.ndarray:
    """Levels in dBFS, ``PLOT_HEIGHT`` rows (low frequency first) by time columns.

    A steady sine reads its RMS level. A row that covers several bins shows the
    loudest, so a narrow tone is not lost between rows.
    """
    x = to_float(samples)
    if x.size < 256:
        raise ValueError("the clip is too short for a spectrogram (%d samples)" % x.size)
    size = _window_size(x.size, rate, hi_hz - lo_hz)
    columns = min(PLOT_WIDTH, 1 + (x.size - size) // max(1, size // 16))
    starts = np.linspace(0, x.size - size, columns).astype(int)
    window = np.hanning(size)
    freqs = np.fft.rfftfreq(size, d=1.0 / rate)

    edges = np.linspace(lo_hz, hi_hz, PLOT_HEIGHT + 1)
    first = np.searchsorted(freqs, edges[:-1])
    last = np.searchsorted(freqs, edges[1:])
    nearest = np.clip(np.round((edges[:-1] + edges[1:]) / 2 * size / rate).astype(int),
                      0, freqs.size - 1)

    out = np.empty((PLOT_HEIGHT, columns))
    for begin in range(0, columns, _BATCH):
        frames = x[starts[begin:begin + _BATCH, None] + np.arange(size)]
        frames = (frames - frames.mean(axis=1, keepdims=True)) * window
        power = 2.0 * np.abs(np.fft.rfft(frames, axis=1)) ** 2 / np.sum(window) ** 2
        for row in range(PLOT_HEIGHT):
            if last[row] > first[row]:
                value = power[:, first[row]:last[row]].max(axis=1)
            else:
                value = power[:, nearest[row]]
            out[row, begin:begin + _BATCH] = value
    return 10.0 * np.log10(np.maximum(out, 10.0 ** (FLOOR_DBFS / 10.0)))


def _color(fraction: np.ndarray) -> np.ndarray:
    at = np.clip(fraction, 0.0, 1.0) * (len(_COLORS) - 1)
    steps = np.arange(len(_COLORS))
    return np.stack([np.interp(at, steps, _COLORS[:, c]) for c in range(3)],
                    axis=-1).round().astype(np.uint8)


def _text(image: np.ndarray, x: int, y: int, text: str) -> None:
    for i, char in enumerate(text):
        bits = np.array([[row >> (4 - c) & 1 for c in range(5)] for row in _GLYPHS[char]],
                        dtype=bool)
        bits = bits.repeat(_TEXT_SCALE, axis=0).repeat(_TEXT_SCALE, axis=1)
        left = x + i * _CHAR_WIDTH
        image[y:y + bits.shape[0], left:left + bits.shape[1]][bits] = 0


def _ticks(lo: float, hi: float, most: int) -> List[float]:
    """At most about *most* round values (1, 2 or 5 times a power of ten) in the range."""
    raw = (hi - lo) / most
    magnitude = 10.0 ** np.floor(np.log10(raw))
    step = magnitude * next(m for m in (1, 2, 5, 10) if m * magnitude >= raw * 0.999)
    first = int(np.ceil(lo / step - 1e-9))
    return [i * step for i in range(first, int(np.floor(hi / step + 1e-9)) + 1)]


def _png(image: np.ndarray) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    height, width, _ = image.shape
    # Each row starts with its filter type, 0 for none.
    rows = np.concatenate([np.zeros((height, 1), dtype=np.uint8),
                           image.reshape(height, width * 3)], axis=1)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows.tobytes(), 6)) + chunk(b"IEND", b""))


def render(samples, rate: int, band: Optional[Tuple[float, float]] = None) -> Tuple[bytes, dict]:
    """(the PNG, what its axes cover): ``band_hz``, ``scale_dbfs``, ``width``, ``height``."""
    lo_hz, hi_hz = band if band is not None else (0.0, rate / 2.0)
    levels = cells(samples, rate, lo_hz, hi_hz)
    top = min(0.0, float(np.ceil(levels.max() / 10.0) * 10.0))
    bottom = max(FLOOR_DBFS, top - RANGE_DB)
    if top <= bottom:  # digital silence
        top = bottom + 10.0

    height, width = _TOP + PLOT_HEIGHT + _BOTTOM, _LEFT + PLOT_WIDTH + _RIGHT
    image = np.full((height, width, 3), 255, dtype=np.uint8)
    across = np.arange(PLOT_WIDTH) * levels.shape[1] // PLOT_WIDTH
    image[_TOP:_TOP + PLOT_HEIGHT, _LEFT:_LEFT + PLOT_WIDTH] = _color(
        (levels[::-1][:, across] - bottom) / (top - bottom))
    scale_x = _LEFT + PLOT_WIDTH + 20
    image[_TOP:_TOP + PLOT_HEIGHT, scale_x:scale_x + _SCALE_WIDTH] = _color(
        np.linspace(1.0, 0.0, PLOT_HEIGHT))[:, None]

    def row_of(value, lo, hi):
        return _TOP + int(round((hi - value) / (hi - lo) * (PLOT_HEIGHT - 1)))

    title_y = _TOP - _CHAR_HEIGHT - 18
    _text(image, _LEFT - 8 - 2 * _CHAR_WIDTH, title_y, "Hz")
    for hz in _ticks(lo_hz, hi_hz, 10):
        y, label = row_of(hz, lo_hz, hi_hz), "%g" % round(hz, 3)
        image[y, _LEFT - 6:_LEFT] = 0
        _text(image, max(0, _LEFT - 8 - len(label) * _CHAR_WIDTH), y - _CHAR_HEIGHT // 2, label)

    _text(image, scale_x, title_y, "dBFS")
    for level in _ticks(bottom, top, 8):
        y = row_of(level, bottom, top)
        image[y, scale_x + _SCALE_WIDTH:scale_x + _SCALE_WIDTH + 6] = 0
        _text(image, scale_x + _SCALE_WIDTH + 8, y - _CHAR_HEIGHT // 2, "%g" % level)

    seconds = len(samples) / rate
    axis_y = _TOP + PLOT_HEIGHT
    for t in _ticks(0.0, seconds, 10):
        x, label = _LEFT + int(round(t / seconds * (PLOT_WIDTH - 1))), "%g" % round(t, 4)
        image[axis_y:axis_y + 6, x] = 0
        _text(image, x - len(label) * _CHAR_WIDTH // 2, axis_y + 10, label)
    _text(image, scale_x, axis_y + 10, "s")

    return _png(image), {"band_hz": [lo_hz, hi_hz], "scale_dbfs": [bottom, top],
                         "width": width, "height": height}
