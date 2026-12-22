# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for sysfs sound-card identity (``audio_id``), against a fake tree.

A real card is ``/sys/class/sound/cardN`` -> ``.../<usb-dev>/<iface>/sound/cardN``,
so the USB device is three directories above the link target.
"""

import pytest

from lager.automation.audio import audio_id


class FakeSound:
    def __init__(self, root):
        self.root = root
        self.usb = root / "usb"
        self.sound = root / "class_sound"
        self.usb.mkdir()
        self.sound.mkdir()

    def add_usb_card(self, number, card_id, vid, pid, serial=None, port="1-2", product="BRIO",
                     interface="1.2", capture=True):
        dev = self.usb / port
        dev.mkdir(exist_ok=True)
        (dev / "idVendor").write_text(vid + "\n")
        (dev / "idProduct").write_text(pid + "\n")
        (dev / "product").write_text(product + "\n")
        if serial:
            (dev / "serial").write_text(serial + "\n")
        card = dev / (port + ":" + interface) / "sound" / ("card%d" % number)
        card.mkdir(parents=True)
        (card / "id").write_text(card_id + "\n")
        (self.sound / ("card%d" % number)).symlink_to(card)
        node = card / ("pcmC%dD0%s" % (number, "c" if capture else "p"))
        node.mkdir()
        (self.sound / node.name).symlink_to(node)

    def add_onboard_card(self, number):
        # No idVendor anywhere above it: not a USB card.
        platform = self.root / "platform" / "dev" / "sound" / ("card%d" % number)
        platform.mkdir(parents=True)
        (platform / "id").write_text("PCH\n")
        (self.sound / ("card%d" % number)).symlink_to(platform)


@pytest.fixture
def fake(tmp_path):
    return FakeSound(tmp_path)


def test_usb_card_is_found_with_its_usb_identity(fake):
    fake.add_usb_card(1, "BRIO", "046d", "085e", serial="B4EA562D")
    cards = audio_id.usb_audio_cards(fake.sound)
    assert cards == [{
        "card": 1, "id": "BRIO", "vid": "046d", "pid": "085e",
        "serial": "B4EA562D", "product": "BRIO", "port_path": "1-2",
    }]


def test_onboard_cards_are_skipped(fake):
    fake.add_onboard_card(0)
    fake.add_usb_card(1, "BRIO", "046d", "085e", serial="S")
    assert [c["card"] for c in audio_id.usb_audio_cards(fake.sound)] == [1]


def test_channel_string_names_the_card_id(fake):
    fake.add_usb_card(3, "BRIO", "046d", "085e", serial="S")
    assert audio_id.alsa_channel(audio_id.usb_audio_cards(fake.sound)[0]) == "hw:CARD=BRIO"


def test_a_serial_address_finds_the_card_even_when_the_number_moved(fake):
    fake.add_usb_card(4, "BRIO", "046d", "085e", serial="B4EA562D")
    card = audio_id.resolve_audio_card(
        "USB0::0x046D::0x085E::B4EA562D::INSTR", "hw:CARD=OLD", fake.sound)
    assert card["card"] == 4


def test_two_identical_cameras_are_told_apart_by_serial(fake):
    fake.add_usb_card(1, "BRIO", "046d", "085e", serial="AAA", port="1-2")
    fake.add_usb_card(2, "BRIO_1", "046d", "085e", serial="BBB", port="1-3")
    card = audio_id.resolve_audio_card(
        "USB0::0x046D::0x085E::BBB::INSTR", "hw:CARD=BRIO", fake.sound)
    assert card["id"] == "BRIO_1"


def test_a_port_address_pins_the_net_to_the_port(fake):
    fake.add_usb_card(1, "BRIO", "046d", "085e", port="1-2")
    fake.add_usb_card(2, "BRIO_1", "046d", "085e", port="1-3")
    card = audio_id.resolve_audio_card("usb-port:1-3", "hw:CARD=BRIO", fake.sound)
    assert card["id"] == "BRIO_1"


def test_a_missing_card_raises_instead_of_using_a_stale_one(fake):
    fake.add_usb_card(1, "OTHER", "1234", "5678", serial="ZZZ")
    with pytest.raises(audio_id.AudioDeviceNotFound, match="B4EA562D"):
        audio_id.resolve_audio_card(
            "USB0::0x046D::0x085E::B4EA562D::INSTR", "hw:CARD=OTHER", fake.sound)


def test_a_missing_port_names_the_ports_that_do_have_cards(fake):
    fake.add_usb_card(1, "BRIO", "046d", "085e", port="1-2")
    with pytest.raises(audio_id.AudioDeviceNotFound, match="1-2"):
        audio_id.resolve_audio_card("usb-port:9-9", "hw:CARD=BRIO", fake.sound)


def test_an_address_with_no_serial_falls_back_to_the_saved_id(fake):
    fake.add_usb_card(2, "BRIO", "046d", "085e")
    card = audio_id.resolve_audio_card(
        "USB0::0x046D::0x085E::::INSTR", "hw:CARD=BRIO", fake.sound)
    assert card["card"] == 2


def test_the_saved_id_is_refused_when_it_is_not_on_the_box(fake):
    fake.add_usb_card(2, "BRIO", "046d", "085e")
    with pytest.raises(audio_id.AudioDeviceNotFound, match="GONE"):
        audio_id.resolve_audio_card("", "hw:CARD=GONE", fake.sound)


def test_only_a_card_with_a_capture_device_can_record(fake):
    fake.add_usb_card(1, "Umik1", "2752", "0007", port="1-2")
    fake.add_usb_card(2, "Speaker", "dead", "beef", port="1-3", capture=False)
    assert [audio_id.can_record(c, fake.sound)
            for c in audio_id.usb_audio_cards(fake.sound)] == [True, False]


def test_a_port_with_two_cards_uses_the_one_the_net_saved(fake):
    fake.add_usb_card(1, "Audio", "1234", "5678", port="1-2")
    fake.add_usb_card(2, "Audio_1", "1234", "5678", port="1-2", interface="1.4")
    card = audio_id.resolve_audio_card("usb-port:1-2", "hw:CARD=Audio_1", fake.sound)
    assert card["card"] == 2
