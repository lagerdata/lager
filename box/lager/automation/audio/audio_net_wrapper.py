# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Audio Net wrapper class for the lager Python API.

Listens through a USB microphone (the one on the Logitech BRIO that also backs
a webcam net) so a test can check that a device makes, or stops making, noise:
a vibration motor's hum, a buzzer, a relay click.
"""
from __future__ import annotations

import os
from typing import Dict, Optional, Tuple

from . import service

Band = Optional[Tuple[float, float]]


class AudioNetWrapper:
    """A microphone net.

    Levels are dBFS against int16 full scale (a full-scale sine reads about
    -3 dBFS RMS). Pass ``band=(low_hz, high_hz)`` to look at one frequency
    range: a vibration motor's hum stands out in its band long before it
    changes the room's overall level.

    There is no built-in threshold, because the right one depends on the
    bench. Measure :meth:`noise_floor` with the device idle, then ask for
    sound a margin above it.

    Example:
        from lager import Net, NetType

        mic = Net.get('brio-mic', NetType.Audio)

        floor = mic.noise_floor(duration=1.0, band=(150, 300))   # motor off
        # ... turn the motor on ...
        assert mic.is_sound_present(band=(150, 300), baseline_dbfs=floor, margin_db=10)
    """

    def __init__(self, name: str, net_config: dict):
        self.name = name
        self.type = 'Audio'  # For compatibility with Net API
        self._config = net_config

    def level(self, duration: float = 1.0, band: Band = None) -> Dict:
        """Listen for ``duration`` seconds and report the levels.

        Returns a dict with ``rms_dbfs``, ``peak_dbfs`` and ``dominant_hz``
        (the strongest frequency, inside ``band`` when one is given). With a
        ``band`` it also has ``band_hz`` and ``band_dbfs``, the level of just
        that frequency range.
        """
        return service.level(self._config, duration, band)

    def noise_floor(self, duration: float = 1.0, band: Band = None) -> float:
        """The detection level in dBFS with the device idle, for use as a baseline.

        The detection level is the ``band`` level when a band is given and the
        overall RMS level when not. Use the same ``band`` here as in the
        checks that compare against it.
        """
        return service.noise_floor(self._config, duration, band)["level_dbfs"]

    def is_sound_present(self, duration: float = 1.0, band: Band = None,
                         threshold_dbfs: Optional[float] = None,
                         baseline_dbfs: Optional[float] = None,
                         margin_db: Optional[float] = None) -> bool:
        """Whether the detection level over ``duration`` seconds beats the threshold.

        State the threshold one of two ways: ``threshold_dbfs`` (absolute), or
        ``baseline_dbfs`` from :meth:`noise_floor` plus ``margin_db`` (default
        10 dB). Giving neither raises ``ValueError``.
        """
        return service.detect(self._config, duration, band, threshold_dbfs,
                              baseline_dbfs, margin_db)["present"]

    def detect(self, duration: float = 1.0, band: Band = None,
               threshold_dbfs: Optional[float] = None,
               baseline_dbfs: Optional[float] = None,
               margin_db: Optional[float] = None) -> Dict:
        """Like :meth:`is_sound_present`, but returns the measurement too.

        The dict has ``present``, ``level_dbfs``, ``threshold_dbfs`` and
        ``dominant_hz``, which is what to print when a check fails.
        """
        return service.detect(self._config, duration, band, threshold_dbfs,
                              baseline_dbfs, margin_db)

    def wait_for_sound(self, timeout: float = 5.0, band: Band = None,
                       threshold_dbfs: Optional[float] = None,
                       baseline_dbfs: Optional[float] = None,
                       margin_db: Optional[float] = None) -> Optional[float]:
        """Listen until the level beats the threshold.

        Returns the seconds from the start of listening to the first quarter
        second window over the threshold, or ``None`` if ``timeout`` seconds
        pass without one. The threshold is stated as in :meth:`is_sound_present`.
        """
        result = service.wait_for_sound(self._config, timeout, band, threshold_dbfs,
                                        baseline_dbfs, margin_db)
        return result["after_s"] if result["met"] else None

    def wait_for_silence(self, timeout: float = 5.0, band: Band = None,
                         threshold_dbfs: Optional[float] = None,
                         baseline_dbfs: Optional[float] = None,
                         margin_db: Optional[float] = None) -> Optional[float]:
        """Listen until the level drops to the threshold or below.

        Returns the seconds from the start of listening to the first quarter
        second window at or under the threshold, or ``None`` if ``timeout``
        seconds pass without one. The threshold is stated as in
        :meth:`is_sound_present`.
        """
        result = service.wait_for_silence(self._config, timeout, band, threshold_dbfs,
                                          baseline_dbfs, margin_db)
        return result["after_s"] if result["met"] else None

    def record(self, duration: float = 3.0, path: Optional[str] = None) -> str:
        """Record ``duration`` seconds (at most 30) to a mono 48 kHz WAV file.

        Without ``path`` the file goes in the run's output folder
        (``lager.output_dir()``), where ``lager python --download`` finds it.
        Returns the path written.
        """
        if path is None:
            from ... import output_dir
            path = os.path.join(output_dir(), "%s.wav" % self.name)
        service.record(self._config, duration, path)
        return path
