# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`tools/run_pip_audit.sh` must pass every ID in its ignore file to pip-audit.

These tests copy the real script next to a controlled ignore file and run it
against a fake `pip-audit` that prints its arguments.
"""

import pathlib
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "tools" / "run_pip_audit.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(tmp_path, ignore_text):
    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copy(SCRIPT, tools / "run_pip_audit.sh")
    (tools / "pip_audit_ignore.txt").write_text(ignore_text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "pip-audit"
    fake.write_text('#!/bin/sh\necho "ARGS: $*"\n')
    fake.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    result = subprocess.run(["bash", str(tools / "run_pip_audit.sh")],
                            capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr
    return [line for line in result.stdout.splitlines() if line.startswith("ARGS: ")][0]


def test_ids_comments_and_blank_lines(tmp_path):
    args = _run(tmp_path, "# header\n\nGHSA-aaaa  # why\nPYSEC-1\n# trailing\n")
    assert args == "ARGS: --skip-editable --ignore-vuln GHSA-aaaa --ignore-vuln PYSEC-1"


def test_last_line_without_newline_is_kept(tmp_path):
    args = _run(tmp_path, "GHSA-aaaa\nGHSA-bbbb")
    assert args == "ARGS: --skip-editable --ignore-vuln GHSA-aaaa --ignore-vuln GHSA-bbbb"


def test_empty_file_passes_no_ignores(tmp_path):
    assert _run(tmp_path, "") == "ARGS: --skip-editable"
