# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""tools/check_linux_impact.py: which changed files need a ledger entry."""

import shutil
import subprocess

import pytest

from tools import check_linux_impact as impact

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    (tmp_path / "box").mkdir()
    (tmp_path / "box" / "plain.py").write_text("a\n")
    (tmp_path / "box" / "café.py").write_text("a\n")
    (tmp_path / "box" / "gone.py").write_text("a\n")
    (tmp_path / "docs.md").write_text("a\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "work")
    monkeypatch.setattr(impact, "REPO", tmp_path)
    return tmp_path


def test_modified_deleted_and_non_ascii_paths_need_an_entry(repo):
    """A path git would quote must still count as a box/ file."""
    (repo / "box" / "plain.py").write_text("b\n")
    (repo / "box" / "café.py").write_text("b\n")
    (repo / "box" / "gone.py").unlink()
    (repo / "docs.md").write_text("b\n")
    assert impact.changed_existing_files("main") == {
        "box/plain.py", "box/café.py", "box/gone.py"}


def test_a_new_file_needs_no_entry(repo):
    (repo / "box" / "new.py").write_text("a\n")
    _git(repo, "add", ".")
    assert impact.changed_existing_files("main") == set()
