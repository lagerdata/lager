# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""zip_dir leaves Python virtual envs out of the upload wherever they sit.

The venv paths it collected were relative to the current directory, then
compared against bare directory names, so a venv was only skipped when the
command ran from the project root and the venv sat at its top level. Run from
anywhere else, or with the venv one level down, the whole venv was zipped and
sent to the box.
"""

from __future__ import annotations

import io
import zipfile

import pytest

from cli.core.utils import zip_dir


def _names(buf):
    return set(zipfile.ZipFile(io.BytesIO(bytes(buf))).namelist())


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "venv" / "lib").mkdir(parents=True)
    (root / "venv" / "pyvenv.cfg").write_text("home = /usr\n")
    (root / "venv" / "lib" / "site.py").write_text("x = 1\n")
    (root / "tools" / ".venv" / "lib").mkdir(parents=True)
    (root / "tools" / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    (root / "tools" / ".venv" / "lib" / "site.py").write_text("x = 1\n")
    (root / "tools" / "helper.py").write_text("y = 2\n")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / "main.py").write_text("print('hi')\n")
    return root


def _assert_venvs_left_out(names):
    assert "main.py" in names
    assert "tools/helper.py" in names
    assert not any(n.startswith("venv/") for n in names), names
    assert not any(n.startswith("tools/.venv/") for n in names), names
    assert not any(n.startswith(".git/") for n in names), names


def test_venvs_skipped_when_run_from_another_directory(project, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _assert_venvs_left_out(_names(zip_dir(str(project), [])))


def test_a_nested_venv_is_skipped_from_the_project_root(project, monkeypatch):
    monkeypatch.chdir(project)
    _assert_venvs_left_out(_names(zip_dir(str(project), [])))


def test_a_folder_named_like_a_venv_is_kept(project, monkeypatch):
    """Only a real venv is left out. The old prefix match also dropped any
    folder whose name merely starts with the venv's, such as venvdata/."""
    (project / "venvdata").mkdir()
    (project / "venvdata" / "keep.txt").write_text("data\n")
    monkeypatch.chdir(project)
    names = _names(zip_dir(str(project), []))
    assert "venvdata/keep.txt" in names, names


def test_venvs_skipped_in_include_dirs(project, tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "run.py").write_text("pass\n")
    monkeypatch.chdir(tmp_path)
    names = _names(zip_dir(str(stage), [], include_dirs={"lib": str(project)}))
    assert "run.py" in names
    assert "lib/main.py" in names
    assert "lib/tools/helper.py" in names
    assert not any(n.startswith("lib/venv/") for n in names), names
    assert not any(n.startswith("lib/tools/.venv/") for n in names), names
