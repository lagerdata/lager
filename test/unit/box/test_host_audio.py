# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Audio nets on a Box whose microphone is on a macOS host (no hardware).

Finding a net's microphone from the address a Linux Box saves, the
``lager instruments`` entry, the agent's audio route, and the container's
measuring code run end to end against that route. ``sounddevice`` is a fake
that "hears" the samples a test gives it.
"""

import base64
import sys
import threading
import types

import numpy as np
import pytest
from flask import Flask

from lager.automation.audio import capture, service
from lager.exceptions import AudioBackendError
from lager.host import audio_rpc, darwin_audio
from lager.hostlink import audio_proxy

RATE = darwin_audio.RATE
BRIO = {"sysfs_name": "01200000", "vid": "046d", "pid": "085e",
        "serial": "0A1B2C3D", "product": "Logitech BRIO"}
ADDRESS = "USB0::0x046D::0x085E::0A1B2C3D::INSTR"
NET = {"name": "brio-mic", "role": "audio", "address": ADDRESS, "pin": "hw:CARD=BRIO"}
SUPPORTED = {
    "Logitech_BRIO_HD": {"vid": "046d", "pid": "085e", "net_type": ["webcam", "audio"]},
    "Logitech_C920": {"vid": "046d", "pid": "082d", "net_type": ["webcam", "audio"]},
}


def tone(freq, amplitude, seconds):
    t = np.arange(int(RATE * seconds)) / RATE
    return np.round(amplitude * 32767 * np.sin(2 * np.pi * freq * t)).astype("<i2")


def mics(*names):
    return lambda: [{"index": i, "name": name} for i, name in enumerate(names)]


# ---- finding the microphone ----------------------------------------------

@pytest.mark.parametrize("address", [ADDRESS, "usb-port:1-2", "USB0::0x046D::0x085E::::INSTR"])
def test_a_linux_boxs_address_finds_the_microphone(address):
    found = darwin_audio.resolve(address, usb_devices=lambda: [BRIO],
                                 inputs=mics("MacBook Pro Microphone", "Logitech BRIO"))
    assert found == {"card": 1, "id": "Logitech BRIO", "vid": "046d", "pid": "085e"}


@pytest.mark.parametrize("address, usb, inputs, message", [
    (ADDRESS, [], ["Logitech BRIO"], "plugged in"),
    (ADDRESS, [BRIO], ["MacBook Pro Microphone"], "lists no microphone"),
    (ADDRESS, [BRIO], ["Logitech BRIO", "Logitech BRIO"], "cannot tell them apart"),
    ("hw:CARD=BRIO", [BRIO], ["Logitech BRIO"], "USB address"),
])
def test_a_microphone_that_cannot_be_picked_is_refused(address, usb, inputs, message):
    with pytest.raises(darwin_audio.MicrophoneError, match=message):
        darwin_audio.resolve(address, usb_devices=lambda: usb, inputs=mics(*inputs))


def test_instruments_lists_the_microphone_as_a_linux_box_does():
    (entry,) = darwin_audio.instruments(SUPPORTED, [BRIO], inputs=mics("Logitech BRIO"))
    assert entry["name"] == "Logitech_BRIO_HD"
    assert entry["address"] == ADDRESS
    assert entry["net_type"] == ["audio"]
    assert entry["channels"] == {"audio": ["hw:CARD=BRIO"]}


def test_no_entry_for_a_usb_device_without_a_microphone():
    assert darwin_audio.instruments(SUPPORTED, [BRIO], inputs=mics()) == []


def test_a_microphone_without_a_camera_is_listed():
    umik = dict(BRIO, vid="2752", pid="0007", serial=None, product="Umik-1  Gain: 18dB")
    (entry,) = darwin_audio.instruments(
        SUPPORTED, [umik], inputs=mics("Umik-1 Gain: 18dB"))
    assert entry["name"] == "USB_Microphone"
    assert entry["address"] == "usb-port:1-2"
    assert entry["channels"] == {"audio": ["hw:CARD=U18dB"]}


def test_a_listing_survives_microphones_that_cannot_be_listed():
    def broken():
        raise darwin_audio.MicrophoneError("not installed")

    assert darwin_audio.instruments(SUPPORTED, [BRIO], inputs=broken) == []


# ---- the agent and the container, end to end ------------------------------

class FakeSoundDevice(types.ModuleType):
    """``sounddevice`` that delivers ``signal`` when a stream starts."""

    def __init__(self):
        super().__init__("sounddevice")
        self.signal = np.zeros(0, dtype="<i2")
        self.open = 0

        outer = self

        class RawInputStream:
            def __init__(self, samplerate, channels, dtype, device, callback):
                assert (samplerate, channels, dtype) == (RATE, 1, "int16")
                self.callback = callback

            def start(self):
                outer.open += 1
                data = outer.signal.tobytes()

                def feed():
                    for start in range(0, len(data), 9600):
                        piece = data[start:start + 9600]
                        self.callback(piece, len(piece) // 2, None, None)

                threading.Thread(target=feed, daemon=True).start()

            def abort(self):
                outer.open -= 1

            def close(self):
                pass

        self.RawInputStream = RawInputStream

    def query_devices(self):
        return [{"name": "Logitech BRIO", "max_input_channels": 2}]

    def _terminate(self):
        pass

    def _initialize(self):
        pass


@pytest.fixture
def mac(monkeypatch):
    """A Mac Box: the agent's route, and the container's code pointed at it."""
    sd = FakeSoundDevice()
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr(darwin_audio, "_usb_devices", lambda: [BRIO])
    monkeypatch.setattr(audio_rpc, "_sessions", {})
    from lager.nets.net import Net
    monkeypatch.setattr(Net, "get_local_nets", classmethod(lambda cls: [dict(NET)]))

    client = audio_rpc.install(Flask("agent")).test_client()

    class Reply:
        def __init__(self, response):
            self.ok = response.status_code < 400
            self.text = response.get_data(as_text=True)
            self.json = response.get_json

    import requests
    monkeypatch.setattr(requests, "post",
                        lambda url, json, timeout: Reply(client.post(audio_rpc.CALL_PATH, json=json)))
    monkeypatch.setenv("LAGER_HOSTLINK", "1")
    monkeypatch.setattr(capture, "_argv", audio_proxy.argv)
    monkeypatch.setattr(capture, "_spawn", audio_proxy.spawn)

    def hear(signal):
        # The settle time every capture throws away, then the signal.
        sd.signal = np.concatenate([tone(500, 0.01, capture.SETTLE_S), signal]).astype("<i2")

    sd.hear = hear
    sd.client = client
    return sd


def test_level_through_the_agent_measures_what_the_microphone_hears(mac):
    mac.hear(tone(200, 0.5, 2.0))
    result = service.level(NET, duration=2.0, band=(150, 250))
    assert result["dominant_hz"] == pytest.approx(200, abs=2)
    assert result["duration_s"] == 2.0
    assert result["card"] == "Logitech BRIO"
    assert mac.open == 0, "the microphone is released"


def test_wait_for_sound_stops_the_recording_at_the_onset(mac):
    mac.hear(np.concatenate([tone(200, 0.001, 0.5), tone(200, 0.3, 1.5)]))
    result = service.wait_for_sound(NET, timeout=2.0, threshold_dbfs=-30.0)
    assert result["met"] is True
    assert result["after_s"] == pytest.approx(0.5, abs=0.01)
    assert mac.open == 0 and audio_rpc._sessions == {}


def test_silence_from_macos_is_reported_not_measured(mac):
    mac.signal = np.zeros(RATE * 2, dtype="<i2")
    with pytest.raises(AudioBackendError, match="Privacy & Security"):
        service.level(NET, duration=1.0)
    assert mac.open == 0


def test_a_net_that_is_not_saved_is_refused(mac):
    with pytest.raises(AudioBackendError, match="No audio net"):
        service.level(dict(NET, name="other"), duration=1.0)


@pytest.mark.parametrize("method, kwargs", [
    ("open", {"net_name": "brio-mic", "seconds": 3600}),
    ("open", {"net_name": "brio-mic", "seconds": 1.5}),
    ("read", {"session": "nope", "size": 100}),
    ("probe", {"net_name": "brio-mic", "extra": 1}),
    ("shell", {}),
])
def test_the_route_refuses_what_it_should(mac, method, kwargs):
    response = mac.client.post(audio_rpc.CALL_PATH, json={"method": method, "kwargs": kwargs})
    assert response.status_code == 400


def test_the_number_of_recordings_is_bounded(mac):
    mac.hear(tone(200, 0.1, 1.0))
    body = {"method": "open", "kwargs": {"net_name": "brio-mic", "seconds": 1}}
    opened = [mac.client.post(audio_rpc.CALL_PATH, json=body)
              for _ in range(audio_rpc.MAX_SESSIONS + 1)]
    assert [r.status_code for r in opened] == [200] * audio_rpc.MAX_SESSIONS + [400]
    for response in opened[:-1]:
        mac.client.post(audio_rpc.CALL_PATH, json={
            "method": "close", "kwargs": {"session": response.get_json()["result"]["session"]}})
    assert mac.open == 0


def test_a_read_returns_the_samples_as_recorded(mac):
    mac.signal = tone(200, 0.5, 1.0)
    session = mac.client.post(audio_rpc.CALL_PATH, json={
        "method": "open", "kwargs": {"net_name": "brio-mic", "seconds": 1}}
    ).get_json()["result"]["session"]
    reply = mac.client.post(audio_rpc.CALL_PATH, json={
        "method": "read", "kwargs": {"session": session, "size": 96000}}).get_json()
    assert base64.b64decode(reply["result"]["pcm"]) == mac.signal.tobytes()
