# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``arecord`` capture and the audio service (no hardware).

``capture._spawn`` is replaced with a fake process whose stdout is the PCM the
test wants "heard", so the real windowing, error mapping and threshold logic
run against known signals.
"""

import io
import wave

import numpy as np
import pytest

from lager.automation.audio import audio_id, capture, service
from lager.automation.audio.audio_net_wrapper import AudioNetWrapper
from lager.exceptions import AudioBackendError

RATE = capture.RATE
NET = {"address": "USB0::0x046D::0x085E::SER::INSTR", "pin": "hw:CARD=BRIO"}
CARD = {"card": 3, "id": "BRIO", "vid": "046d", "pid": "085e",
        "serial": "SER", "product": "BRIO", "port_path": "1-2"}


def tone(freq, amplitude, seconds):
    t = np.arange(int(RATE * seconds)) / RATE
    return np.round(amplitude * 32767 * np.sin(2 * np.pi * freq * t)).astype("<i2")


def silence(seconds):
    return np.zeros(int(RATE * seconds), dtype="<i2")


class FakeProc:
    def __init__(self, pcm=b"", stderr=b"", returncode=0):
        self.stdout = io.BytesIO(pcm)
        self.stderr = io.BytesIO(stderr)
        self.returncode = None
        self._final = returncode
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = self._final
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


@pytest.fixture
def hear(monkeypatch):
    """Make the next capture hear *signal*; records the arecord argv."""
    calls = []

    def install(signal=None, stderr=b"", returncode=0):
        # Every capture opens with the device's loud transient, ahead of the
        # signal: a measurement that sees it is wrong.
        pcm = b"" if signal is None else (
            tone(500, 0.9, capture.SETTLE_S).tobytes()
            + np.asarray(signal, dtype="<i2").tobytes())

        def spawn(argv):
            calls.append(argv)
            return FakeProc(pcm, stderr, returncode)

        monkeypatch.setattr(capture, "_spawn", spawn)
        return calls

    monkeypatch.setattr(service, "resolve_audio_card", lambda address, saved: CARD)
    return install


# ---- capture -------------------------------------------------------------

def test_capture_asks_arecord_for_mono_48k_through_plughw(hear):
    calls = hear(silence(1.0))
    capture.capture(3, "BRIO", 1.0)
    argv = calls[0]
    assert argv[0] == "arecord"
    assert argv[argv.index("-D") + 1] == "plughw:3,0"
    assert argv[argv.index("-c") + 1] == "1"
    assert argv[argv.index("-r") + 1] == "48000"
    assert argv[argv.index("-f") + 1] == "S16_LE"
    # 1 s asked for plus the settle time, rounded up to whole seconds.
    assert argv[argv.index("-d") + 1] == "2"


def test_the_start_up_transient_is_not_part_of_the_capture(hear):
    hear(silence(1.0))
    samples = capture.capture(3, "BRIO", 1.0)
    assert len(samples) == RATE
    assert not samples.any()


def test_a_microphone_that_settles_slowly_has_more_discarded(hear, monkeypatch):
    calls = hear(None)
    ipevo = dict(CARD, id="I120", vid="1778", pid="d00e")
    monkeypatch.setattr(service, "resolve_audio_card", lambda address, saved: ipevo)
    pcm = np.concatenate([tone(500, 0.9, 0.5), silence(2.0)]).tobytes()

    def spawn(argv):
        calls.append(argv)
        return FakeProc(pcm)

    monkeypatch.setattr(capture, "_spawn", spawn)
    result = service.level(NET, duration=1.0)
    assert result["peak_dbfs"] < -90
    assert calls[0][calls[0].index("-d") + 1] == "2"


def test_a_fractional_duration_rounds_the_arecord_time_up_and_trims_the_samples(hear):
    calls = hear(silence(1.0))
    samples = capture.capture(3, "BRIO", 0.5)
    assert calls[0][calls[0].index("-d") + 1] == "1"
    assert len(samples) == RATE // 2


def test_windows_are_cut_to_the_requested_size(hear):
    hear(silence(1.0))
    sizes = [len(w) for w in capture.windows(3, "BRIO", 1.0, window_s=0.25)]
    assert sizes == [RATE // 4] * 4


def test_closing_the_stream_early_kills_arecord(monkeypatch):
    proc = FakeProc(silence(2.0).tobytes())
    monkeypatch.setattr(capture, "_spawn", lambda argv: proc)
    stream = capture.windows(3, "BRIO", 2.0, window_s=0.25)
    next(stream)
    stream.close()
    assert proc.killed


@pytest.mark.parametrize("stderr, expected", [
    (b"audio open error: Device or resource busy", "busy"),
    (b"audio open error: No such file or directory", "udev rule"),
    (b"audio open error: Permission denied", "udev rule"),
    (b"arecord: set_params:1352: Sample format non available", "48 kHz mono"),
])
def test_arecord_failures_are_explained(hear, stderr, expected):
    hear(None, stderr=stderr, returncode=1)
    with pytest.raises(AudioBackendError, match=expected):
        capture.capture(3, "BRIO", 1.0)


def test_a_missing_arecord_says_to_update_the_box(monkeypatch):
    def spawn(argv):
        raise FileNotFoundError("arecord")

    monkeypatch.setattr(capture, "_spawn", spawn)
    with pytest.raises(AudioBackendError, match="alsa-utils"):
        capture.capture(3, "BRIO", 1.0)


def test_write_wav_round_trips(tmp_path):
    path = str(tmp_path / "clip.wav")
    capture.write_wav(path, tone(200, 0.5, 0.5))
    with wave.open(path, "rb") as clip:
        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, RATE)
        assert clip.getnframes() == RATE // 2


# ---- service -------------------------------------------------------------

def test_level_reports_the_band_and_dominant_frequency(hear):
    hear(tone(200, 0.5, 1.0))
    result = service.level(NET, duration=1.0, band=(150, 250))
    assert result["band_dbfs"] == pytest.approx(result["rms_dbfs"], abs=0.5)
    assert result["dominant_hz"] == pytest.approx(200, abs=2)
    assert result["card"] == "BRIO"


@pytest.mark.parametrize("duration", [0, 0.01, 61, "abc", None])
def test_level_rejects_a_bad_duration(hear, duration):
    hear(silence(1.0))
    with pytest.raises(ValueError):
        service.level(NET, duration=duration)


def test_record_is_capped_at_30_seconds(hear):
    hear(silence(1.0))
    with pytest.raises(ValueError, match="30"):
        service.record(NET, duration=31)


def test_band_above_nyquist_is_refused(hear):
    hear(silence(1.0))
    with pytest.raises(ValueError, match="Nyquist"):
        service.level(NET, band=(100, 30000))


def test_detect_sees_a_tone_over_a_baseline_and_not_silence(hear):
    hear(tone(200, 0.05, 1.0))
    loud = service.detect(NET, band=(150, 250), baseline_dbfs=-90.0, margin_db=10)
    assert loud["present"] is True and loud["threshold_dbfs"] == -80.0

    hear(silence(1.0))
    quiet = service.detect(NET, band=(150, 250), baseline_dbfs=-90.0, margin_db=10)
    assert quiet["present"] is False


def test_the_threshold_must_be_stated_one_way(hear):
    hear(silence(1.0))
    with pytest.raises(ValueError, match="no threshold"):
        service.detect(NET)
    with pytest.raises(ValueError, match="not both"):
        service.detect(NET, threshold_dbfs=-50, baseline_dbfs=-60)


def test_margin_defaults_to_10_db_over_the_baseline():
    assert service.resolve_threshold(baseline_dbfs=-70.0) == -60.0


def test_wait_for_sound_reports_the_onset_on_the_audio_clock(hear):
    # 1.0 s of silence, then a tone: onset in the window starting at 1.0 s.
    hear(np.concatenate([silence(1.0), tone(200, 0.3, 1.0)]))
    result = service.wait_for_sound(NET, timeout=2.0, band=(150, 250), threshold_dbfs=-40.0)
    assert result["met"] is True
    assert result["after_s"] == pytest.approx(1.0, abs=0.01)


def test_wait_for_sound_times_out_on_silence(hear):
    hear(silence(2.0))
    result = service.wait_for_sound(NET, timeout=2.0, threshold_dbfs=-40.0)
    assert result["met"] is False and result["after_s"] is None


def test_wait_for_silence_reports_when_the_tone_stops(hear):
    hear(np.concatenate([tone(200, 0.3, 1.0), silence(1.0)]))
    result = service.wait_for_silence(NET, timeout=2.0, band=(150, 250), threshold_dbfs=-40.0)
    assert result["met"] is True
    assert result["after_s"] == pytest.approx(1.0, abs=0.01)


def test_a_missing_card_surfaces_as_a_backend_error(monkeypatch):
    def gone(address, saved):
        raise audio_id.AudioDeviceNotFound("No sound card for 046d:085e")

    monkeypatch.setattr(service, "resolve_audio_card", gone)
    with pytest.raises(AudioBackendError, match="No sound card"):
        service.level(NET)


# ---- wrapper -------------------------------------------------------------

def test_wrapper_returns_plain_values(hear):
    mic = AudioNetWrapper("brio-mic", NET)
    hear(tone(200, 0.05, 1.0))
    assert mic.is_sound_present(band=(150, 250), baseline_dbfs=-90.0) is True
    hear(silence(1.0))
    assert isinstance(mic.noise_floor(), float)
    hear(np.concatenate([silence(0.5), tone(200, 0.3, 1.5)]))
    assert mic.wait_for_sound(timeout=2.0, band=(150, 250), threshold_dbfs=-40.0) == pytest.approx(0.5, abs=0.01)
    hear(silence(2.0))
    assert mic.wait_for_sound(timeout=2.0, threshold_dbfs=-40.0) is None


def test_spectrum_lists_the_tones_and_what_was_measured(hear):
    hear(tone(1000, 0.1, 2.0))
    result = service.spectrum(NET, duration=2.0, band=(500, 1500), peaks=1)
    (peak,) = result["peaks"]
    assert peak["hz"] == pytest.approx(1000, abs=0.1)
    assert peak["dbfs"] == pytest.approx(-23.01, abs=0.1)
    assert result["resolution_hz"] == 1.0 and result["band_hz"] == [500.0, 1500.0]
    assert result["duration_s"] == 2.0 and result["card"] == "BRIO"


@pytest.mark.parametrize("peaks", [0, 101, 2.5, "3", True, None])
def test_spectrum_refuses_a_bad_peak_count(hear, peaks):
    calls = hear(silence(1.0))
    with pytest.raises(ValueError, match="peaks"):
        service.spectrum(NET, peaks=peaks)
    assert calls == []


def test_spectrogram_is_capped_at_30_seconds(hear):
    calls = hear(silence(1.0))
    with pytest.raises(ValueError, match="30"):
        service.spectrogram(NET, duration=31)
    assert calls == []


def test_wrapper_spectrogram_writes_a_png_into_the_output_dir(hear, tmp_path, monkeypatch):
    import lager
    monkeypatch.setattr(lager, "output_dir", lambda: str(tmp_path), raising=False)
    hear(tone(1000, 0.1, 1.0))
    path = AudioNetWrapper("mic1", NET).spectrogram(duration=1.0)
    assert path == str(tmp_path / "mic1.png")
    assert (tmp_path / "mic1.png").read_bytes().startswith(b"\x89PNG")


def test_wrapper_record_writes_into_the_output_dir(hear, tmp_path, monkeypatch):
    monkeypatch.setenv("LAGER_OUTPUT_DIR", str(tmp_path))
    import lager.run_assertions as run_assertions
    monkeypatch.setattr(run_assertions, "_OUTPUT_ENV", "LAGER_OUTPUT_DIR")
    hear(tone(200, 0.3, 1.0))
    path = AudioNetWrapper("brio-mic", NET).record(duration=1.0)
    assert path == str(tmp_path / "brio-mic.wav")
    with wave.open(path, "rb") as clip:
        assert clip.getnframes() == RATE


# ---- Net.get ---------------------------------------------------------------

AUDIO_RECORD = {"name": "brio-mic", "role": "audio", "instrument": "Logitech_BRIO_HD",
                "address": "USB0::0x046D::0x085E::SER::INSTR", "pin": "hw:CARD=BRIO"}


def test_audio_role_has_a_net_type():
    from lager.nets.constants import NetType
    assert NetType.from_role("audio") is NetType.Audio
    assert NetType.Audio.device_type is None


def test_net_get_returns_the_audio_wrapper(monkeypatch):
    from lager.nets.constants import NetType
    from lager.nets.net import Net
    monkeypatch.delenv("LAGER_HOSTLINK", raising=False)
    monkeypatch.setattr(Net, "get_local_nets", classmethod(lambda cls: [dict(AUDIO_RECORD)]))
    net = Net.get("brio-mic", NetType.Audio)
    assert isinstance(net, AudioNetWrapper)
    assert net.name == "brio-mic"


def test_net_get_on_a_mac_box_returns_the_same_wrapper(monkeypatch):
    from lager.nets.constants import NetType
    from lager.nets.net import Net
    monkeypatch.setenv("LAGER_HOSTLINK", "1")
    monkeypatch.setattr(Net, "get_local_nets", classmethod(lambda cls: [dict(AUDIO_RECORD)]))
    assert isinstance(Net.get("brio-mic", NetType.Audio), AudioNetWrapper)
