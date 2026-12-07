# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The Rust gate's change detection must see a large change.

`rust-checks.yml` runs its cargo steps on a pull request only when the
"Detect rust changes" step finds a change under `box/oscilloscope-daemon/`.
It used to pipe `git diff --name-only` into `grep -q .`. GitHub runs a
`shell: bash` step with pipefail, and grep exits at the first path, so when
the path list was longer than the pipe buffer git died of SIGPIPE, the
pipeline failed, and the step reported no rust change. Every cargo step was
then skipped and the required check passed.

These tests run the step's own shell, as GitHub runs it, in a scratch git
repository with an `origin/main` to diff against.
"""

import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "rust-checks.yml"
STEP = "Detect rust changes"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def _step():
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job.get("steps") or []:
            if step.get("name") == STEP:
                return step
    raise AssertionError(f"rust-checks.yml has no '{STEP}' step")


def test_the_step_runs_under_bash():
    assert _step().get("shell") == "bash"


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None,
                    reason="needs bash and git")
class TestDetect:
    def _repo(self, tmp_path, files):
        env = dict(os.environ, **GIT_ENV)

        def git(*args):
            subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True,
                           capture_output=True)

        git("init", "-q", "-b", "main")
        (tmp_path / "README.md").write_text("base\n")
        git("add", "-A")
        git("commit", "-q", "-m", "base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        for rel in files:
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("change\n")
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", "change")
        return env

    def _run(self, tmp_path, files):
        env = self._repo(tmp_path, files)
        out = tmp_path / "github_output"
        env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_BASE_REF="main",
                   GITHUB_OUTPUT=str(out))
        # GitHub runs a `shell: bash` step as `bash -e -o pipefail {0}`.
        res = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", _step()["run"]],
                             cwd=tmp_path, env=env, capture_output=True, text=True)
        assert res.returncode == 0, res.stdout + res.stderr
        return out.read_text()

    def test_no_rust_change_skips(self, tmp_path):
        assert "rust_changed=false" in self._run(tmp_path, ["docs/page.md"])

    def test_a_small_rust_change_runs(self, tmp_path):
        files = ["box/oscilloscope-daemon/daemon/src/main.rs"]
        assert "rust_changed=true" in self._run(tmp_path, files)

    def test_a_workflow_change_runs(self, tmp_path):
        files = [".github/workflows/rust-checks.yml"]
        assert "rust_changed=true" in self._run(tmp_path, files)

    def test_a_change_longer_than_the_pipe_buffer_runs(self, tmp_path):
        # About 300 KB of paths: several times a 64 KB pipe buffer, so git is
        # still writing when a reader that stops at the first line exits.
        files = [f"box/oscilloscope-daemon/vendor/crate_{i:04d}/"
                 f"{'a_long_source_file_name_' * 3}{i:04d}.rs"
                 for i in range(2500)]
        assert "rust_changed=true" in self._run(tmp_path, files)
