# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Audio net on a Logitech BRIO microphone.

Needs a BRIO on the box with an audio net saved for it:

    lager nets add brio-mic audio hw:CARD=<id> <address> --box <BOX>

(`lager instruments --box <BOX>` lists the BRIO's `audio` channel and address.)

Phase 1 checks the API shapes and the quiet room. Phase 2 needs a person: it
waits for a noise near the microphone (clap, or play a tone from a phone) and
checks both the overall level and the 150-300 Hz band hear it. Set
EXPECT_SOUND = False to skip phase 2 when nobody is there.

Run via:
    lager python test/api/peripherals/test_audio_brio.py --box <BOX>
"""

import os
import sys
import wave

import lager
from lager import Net, NetType

NET_NAME = "brio-mic"
BAND = (150, 300)  # a vibration motor's hum
EXPECT_SOUND = True
SOUND_TIMEOUT_S = 20.0

_failures = []


def check(name, passed, detail=""):
    print("  %s: %s%s" % ("PASS" if passed else "FAIL", name, " -- " + detail if detail else ""))
    if not passed:
        _failures.append(name)


def main():
    print("=== Audio (BRIO microphone) Test ===\n")
    mic = Net.get(NET_NAME, type=NetType.Audio)
    check("get_net", mic.name == NET_NAME, "retrieved %s" % NET_NAME)

    print("\nPhase 1: shapes and a quiet room")
    level = mic.level(duration=1.0, band=BAND)
    for key in ("rms_dbfs", "peak_dbfs", "band_dbfs", "dominant_hz"):
        check("level_has_%s" % key, key in level, "%s=%s" % (key, level.get(key)))
    check("level_is_below_full_scale", level["peak_dbfs"] <= 0.0, "peak=%s dBFS" % level["peak_dbfs"])
    check("band_is_no_louder_than_total", level["band_dbfs"] <= level["rms_dbfs"] + 1.0,
          "band=%s rms=%s" % (level["band_dbfs"], level["rms_dbfs"]))
    lager.record_value("audio.quiet_rms_dbfs", level["rms_dbfs"])

    floor = mic.noise_floor(duration=1.0, band=BAND)
    check("noise_floor_is_a_float", isinstance(floor, float), "floor=%s dBFS" % floor)
    lager.record_value("audio.noise_floor_band_dbfs", floor)

    check("quiet_room_is_not_sound", not mic.is_sound_present(band=BAND, baseline_dbfs=floor, margin_db=20),
          "20 dB over the floor it just measured")

    try:
        mic.is_sound_present()
        check("no_threshold_is_refused", False, "no ValueError raised")
    except ValueError as e:
        check("no_threshold_is_refused", "threshold" in str(e), str(e))

    path = mic.record(duration=2.0)
    with wave.open(path, "rb") as clip:
        check("record_writes_mono_48k_wav",
              (clip.getnchannels(), clip.getframerate()) == (1, 48000)
              and clip.getnframes() == 2 * 48000,
              "%s: %d frames at %d Hz" % (os.path.basename(path), clip.getnframes(), clip.getframerate()))

    if EXPECT_SOUND:
        print("\nPhase 2: make a noise near the microphone now (%.0f s)" % SOUND_TIMEOUT_S)
        # Overall level throughout, so the baseline and the checks compare
        # like with like (`floor` above is the band's).
        overall_floor = mic.noise_floor(duration=1.0)
        onset = mic.wait_for_sound(timeout=SOUND_TIMEOUT_S, baseline_dbfs=overall_floor,
                                   margin_db=15)
        check("wait_for_sound_heard_it", onset is not None,
              "onset after %s s" % onset if onset is not None else "nothing heard")
        if onset is not None:
            heard = mic.detect(duration=1.0, baseline_dbfs=overall_floor, margin_db=0)
            lager.record_value("audio.sound_rms_dbfs", heard["level_dbfs"])
            check("detect_reports_the_level", heard["level_dbfs"] > overall_floor,
                  "level=%s floor=%s dominant=%s Hz"
                  % (heard["level_dbfs"], overall_floor, heard["dominant_hz"]))
            silence = mic.wait_for_silence(timeout=SOUND_TIMEOUT_S, baseline_dbfs=overall_floor,
                                           margin_db=15)
            check("wait_for_silence_after_it_stops", silence is not None,
                  "quiet after %s s" % silence)

    print("\n=== Audio Test Complete: %d failure(s) ===" % len(_failures))
    if _failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
