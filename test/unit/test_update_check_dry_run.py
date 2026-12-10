# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The lifecycle's `update --check` step names its own failure.

The step reads `lager hello`'s Version: line before and after the dry run and
fails with an `::error` annotation when they differ or when one is missing. It
runs under `shell: bash`, which GitHub starts with -e and pipefail, so a hello
that failed or printed no Version: line ended the step on the assignment
itself: the step still failed, but with no annotation, and the empty-version
branch of the comparison could never run.

These tests run the step's own shell against a stand-in `lager`, under the
same flags GitHub uses.
"""

import os
import pathlib
import shutil
import stat
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "update-regression.yml"
STEP = "Update dry run (--check)"
SHA = "0123456789abcdef0123456789abcdef01234567"
CHANGED = "::error title=update --check changed the box::"

IN_SYNC = "Update preview\n  Code: in sync\nNothing to do."


def _step_run():
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == STEP:
                return step["run"].replace("${{ github.sha }}", SHA)
    raise AssertionError(f"no '{STEP}' step in {WORKFLOW.name}")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestDryRunStep:
    def _run(self, tmp_path, hellos, check_out=IN_SYNC, check_rc=0):
        """`hellos` is one (stdout, rc) pair per `lager hello` call, in order."""
        count = tmp_path / "hello-count"
        count.write_text("0")
        script = ["#!/bin/bash", 'if [ "$1" = hello ]; then',
                  f'  n=$(cat "{count}"); echo $((n + 1)) > "{count}"']
        for i, (out, rc) in enumerate(hellos):
            script += [f'  if [ "$n" = {i} ]; then',
                       f"    cat <<'EOF'\n{out}\nEOF",
                       f"    exit {rc}", "  fi"]
        script += ["  exit 1", "fi",
                   'if [ "$1" = update ]; then',
                   f"  cat <<'EOF'\n{check_out}\nEOF",
                   f"  exit {check_rc}", "fi", "exit 0"]
        fake = tmp_path / "lager"
        fake.write_text("\n".join(script) + "\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        step = tmp_path / "step.sh"
        step.write_text(_step_run())
        env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}",
                   LAGER_BOX="MASTER")
        # GitHub's `shell: bash` is `bash --noprofile --norc -eo pipefail {0}`.
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(step)],
            env=env, capture_output=True, text=True)

    def test_an_unchanged_box_passes(self, tmp_path):
        res = self._run(tmp_path, [("Version: 0.60.0", 0), ("Version: 0.60.0", 0)])
        assert res.returncode == 0, res.stdout + res.stderr

    def test_a_moved_box_fails_with_its_annotation(self, tmp_path):
        res = self._run(tmp_path, [("Version: 0.60.0", 0), ("Version: 0.59.0", 0)])
        assert res.returncode == 1
        assert CHANGED in res.stdout

    def test_a_box_that_stops_answering_after_the_check_is_annotated(self, tmp_path):
        """The case the comparison exists for: --check left the box broken."""
        res = self._run(tmp_path, [("Version: 0.60.0", 0),
                                   ("Error: cannot reach box", 1)])
        assert res.returncode == 1
        assert CHANGED in res.stdout, (
            "the step ended without saying why; -e and pipefail stopped it "
            "on the `after=` assignment\n" + res.stdout + res.stderr)

    def test_no_version_line_before_the_check_is_annotated(self, tmp_path):
        res = self._run(tmp_path, [("Lager box MASTER is online", 0),
                                   ("Lager box MASTER is online", 0)])
        assert res.returncode == 1
        assert CHANGED in res.stdout, res.stdout + res.stderr
