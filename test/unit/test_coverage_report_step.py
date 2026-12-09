# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The coverage job's summary must show the lowest-covered modules.

`static-checks.yml`'s coverage job exists to spot the modules the unit gate
never touches, and its "Report" step says "Lowest-covered first". It runs
`coverage report --sort=cover`, which lists modules in ascending order of
coverage, and then cut that list with `tail -40`. With more than 40 modules
under 100%, `tail` kept the HIGHEST-covered rows and dropped every
lowest-covered one.

These tests run the step's own shell, as GitHub runs it, against a stand-in
`python` that prints a canned ascending report.
"""

import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "static-checks.yml"
STEP = "Report"

ROWS = 120


def _step():
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = doc["jobs"]["coverage"]
    for step in job.get("steps") or []:
        if step.get("name") == STEP:
            return step
    raise AssertionError(f"the coverage job has no '{STEP}' step")


def test_the_step_runs_under_bash_and_sorts_ascending():
    step = _step()
    assert step.get("shell") == "bash"
    assert "--sort=cover" in step["run"]


def _canned_report():
    # The layout `coverage report --skip-covered --sort=cover` prints:
    # header, rule, rows in ascending order of coverage, rule, TOTAL, a blank
    # line and the skipped-files note.
    lines = ["Name" + " " * 40 + "Stmts   Miss  Cover", "-" * 64]
    for i in range(ROWS):
        pct = i * 99 // ROWS
        lines.append(f"cli/module_{i:03d}.py" + " " * 24
                     + f"100  {100 - pct:5d}  {pct:3d}%")
    lines += ["-" * 64, "TOTAL" + " " * 34 + "12000   6000    50%", "",
              "7 files skipped due to complete coverage."]
    return "\n".join(lines) + "\n"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_summary_keeps_the_lowest_covered_modules_and_the_total(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    report = tmp_path / "report.txt"
    report.write_text(_canned_report())
    fake = bindir / "python"
    fake.write_text(f'#!/bin/sh\ncat "{report}"\n')
    fake.chmod(0o755)
    summary = tmp_path / "summary.md"
    env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
               GITHUB_STEP_SUMMARY=str(summary))
    # GitHub runs a `shell: bash` step as `bash -e -o pipefail {0}`.
    res = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", _step()["run"]],
                         cwd=tmp_path, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    out = summary.read_text()
    # The least-covered modules are the reason the report exists.
    assert "cli/module_000.py" in out
    assert "cli/module_039.py" in out
    # The list is still capped, so the best-covered modules are left out.
    assert f"cli/module_{ROWS - 1:03d}.py" not in out
    # The header and the total survive the cap.
    assert "Stmts   Miss  Cover" in out
    assert "TOTAL" in out
