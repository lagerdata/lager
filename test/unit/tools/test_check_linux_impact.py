# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""tools/check_linux_impact.py: which changed files need a ledger entry."""

import shutil
import subprocess

import pytest

from tools import check_linux_impact as impact

def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Only the tests that build a scratch repository need git; the ledger
    # parser tests below run without it.
    if shutil.which("git") is None:
        pytest.skip("needs git")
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


def test_the_ledger_parser_keeps_a_valid_entry_and_skips_comments():
    entries, problems = impact.parse_ledger(
        "# a comment\n"
        "\n"
        "box/a.py | does a thing | Medium | unit suite\n")
    assert problems == []
    assert entries == {"box/a.py": {
        "effect": "does a thing", "risk": "medium", "verified": "unit suite"}}


@pytest.mark.parametrize("line, why", [
    ("box/a.py | effect | low", "expected 4 non-empty fields"),
    ("box/a.py | effect | low | checked | extra", "expected 4 non-empty fields"),
    ("box/a.py |  | low | checked", "expected 4 non-empty fields"),
    ("box/a.py | effect | none | checked", "risk must be low, medium or high"),
])
def test_the_ledger_parser_rejects_a_malformed_line(line, why):
    """A malformed line must be reported, not quietly accepted as an entry."""
    entries, problems = impact.parse_ledger(line + "\n")
    assert entries == {}
    assert len(problems) == 1
    assert problems[0].startswith("ledger line 1: " + why)


def test_the_ledger_parser_rejects_a_path_listed_twice():
    """The second entry must not silently replace the first."""
    entries, problems = impact.parse_ledger(
        "box/a.py | first | low | checked\n"
        "box/a.py | second | high | checked\n")
    assert problems == ["ledger line 2: box/a.py is listed twice"]
    assert entries["box/a.py"]["effect"] == "first"
