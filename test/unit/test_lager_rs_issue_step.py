# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The lager-rs issue step must not open a duplicate when its search fails.

`lager-rs-api-check.yml` opens one lager-rs issue per release whose box API
changed, and first searches for an issue with the same title so a re-run does
not open a second one. The search was piped into `grep -x -F` with `|| true`
around the whole pipeline. That was meant for grep's no-match exit, but under
pipefail it also hid a failed `gh issue list`: the step read "no existing
issue" and opened a duplicate.

These tests run the step's own shell, as GitHub runs it, with a stub `gh` on
PATH.
"""

import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "lager-rs-api-check.yml"
STEP = "Open a lager-rs issue"
TAG = "v9.9.9"
TITLE = f"Box API changes in lager {TAG}"

GH_STUB = """#!/bin/bash
case "$1 $2" in
    "issue list")
        if [ -n "${GH_LIST_FAIL:-}" ]; then
            echo "HTTP 502: search unavailable" >&2
            exit 1
        fi
        printf '%s' "${GH_LIST_OUT:-}"
        ;;
    "issue create")
        echo created >> "$GH_CREATED"
        ;;
    *)
        exit 3
        ;;
esac
"""


def _step():
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job.get("steps") or []:
            if step.get("name") == STEP:
                return step
    raise AssertionError(f"lager-rs-api-check.yml has no '{STEP}' step")


def test_the_step_runs_under_bash():
    assert _step().get("shell") == "bash"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestDedupe:
    def _run(self, tmp_path, **gh_env):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        gh = bindir / "gh"
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        (tmp_path / "report.md").write_text("report\n")
        created = tmp_path / "created"
        env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
                   GH_TOKEN="token", TAG=TAG, RUNNER_TEMP=str(tmp_path),
                   GH_CREATED=str(created), **gh_env)
        # GitHub runs a `shell: bash` step as `bash -e -o pipefail {0}`.
        res = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", _step()["run"]],
                             cwd=tmp_path, env=env, capture_output=True, text=True,
                             check=False)
        return res, created.exists()

    def test_failed_search_fails_the_step_without_creating(self, tmp_path):
        res, created = self._run(tmp_path, GH_LIST_FAIL="1")
        assert not created, res.stdout + res.stderr
        assert res.returncode != 0

    def test_existing_issue_is_not_duplicated(self, tmp_path):
        res, created = self._run(tmp_path, GH_LIST_OUT=f"{TITLE}\n")
        assert res.returncode == 0, res.stderr
        assert not created

    def test_no_match_creates_the_issue(self, tmp_path):
        res, created = self._run(tmp_path, GH_LIST_OUT="")
        assert res.returncode == 0, res.stderr
        assert created

    def test_a_different_title_is_not_a_match(self, tmp_path):
        res, created = self._run(tmp_path, GH_LIST_OUT=f"{TITLE} (draft)\n")
        assert res.returncode == 0, res.stderr
        assert created
