# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""get_includes_from_config tolerates malformed .lager includes."""
import json
import os

from cli.config import get_includes_from_config


def _write(tmp_path, data):
    path = tmp_path / ".lager"
    path.write_text(json.dumps(data))
    return str(path)


def test_relative_source_resolves_against_config_dir(tmp_path):
    path = _write(tmp_path, {"includes": {"dtest": "../dtest"}})
    expected = os.path.abspath(os.path.join(str(tmp_path), "../dtest"))
    assert get_includes_from_config(path) == {"dtest": expected}


def test_non_string_sources_are_skipped(tmp_path):
    path = _write(tmp_path, {"includes": {"a": None, "b": 5, "c": ["x"], "d": "/abs/d"}})
    assert get_includes_from_config(path) == {"d": "/abs/d"}


def test_non_object_root_returns_empty(tmp_path):
    path = _write(tmp_path, ["includes"])
    assert get_includes_from_config(path) == {}
