# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The USB-202 GPIO state cache file is data, never code.

``USB202GPIO`` keeps its last-written levels in a JSON file at a fixed path in
/tmp, with tuple keys stored as their ``str()`` form. Reading them back with
``eval`` ran any expression a local user wrote into that file inside the box
process. These tests point the cache at a temp file and check that a key with
a side effect is not executed, while genuine keys still round-trip.
"""

import json

import pytest

from lager.io.gpio.usb202 import USB202GPIO


@pytest.fixture
def gpio(tmp_path, monkeypatch):
    monkeypatch.setattr(USB202GPIO, "_CACHE_FILE", str(tmp_path / "cache.json"))
    return USB202GPIO("dio", 3, unique_id="0252829E")


def test_cache_key_expression_is_not_executed(gpio, tmp_path):
    marker = tmp_path / "pwned"
    hostile = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    with open(USB202GPIO._CACHE_FILE, "w") as f:
        json.dump({hostile: {"value": 1, "is_output": True}}, f)

    cache = gpio._load_cache_from_file()

    assert not marker.exists(), "a cache key was evaluated as code"
    assert cache == {}


def test_non_tuple_and_garbage_keys_are_skipped(gpio):
    with open(USB202GPIO._CACHE_FILE, "w") as f:
        json.dump({
            "not python": {"value": 0, "is_output": False},
            "42": {"value": 0, "is_output": False},
            "('0252829E', 3)": {"value": 1, "is_output": True},
        }, f)

    assert gpio._load_cache_from_file() == {
        ("0252829E", 3): {"value": 1, "is_output": True},
    }


def test_cached_state_round_trips(gpio):
    gpio._set_cached_state(1, True)
    assert gpio._get_cached_state() == {"value": 1, "is_output": True}

    other = USB202GPIO("dio", "DIO5", unique_id="0252829E")
    assert other._get_cached_state() == {"value": None, "is_output": False}
