# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The packaging gate's agent guide step must fail when no topic can be listed.

`packaging.yml` proves that both the wheel and the sdist ship the agent guide
by printing every topic that `lager agent guide --list` names. The list was
read inside the `for` word list, `for topic in $(lager agent guide --list)`.
Bash ignores the exit status of a command substitution there, even under
`-e`, so a `--list` that failed or printed nothing ran the loop zero times and
the step printed "every agent guide topic prints" and passed.

These tests run the step's own shell, as GitHub runs a `shell: bash` step,
against a stand-in `lager` in each venv.
"""

import os
import pathlib
import shutil
import stat
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "packaging.yml"
STEP = "The wheel and sdist ship the agent guide"


def _step():
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job.get("steps") or []:
            if step.get("name") == STEP:
                return step
    raise AssertionError(f"packaging.yml has no '{STEP}' step")


def test_the_step_runs_under_bash():
    assert _step().get("shell") == "bash"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestStep:
    def _run(self, tmp_path, list_out, list_rc=0, topic_out="text"):
        for env in ("wheelenv", "sdistenv"):
            bindir = tmp_path / env / "bin"
            bindir.mkdir(parents=True)
            fake = bindir / "lager"
            fake.write_text(
                "#!/bin/bash\n"
                'if [ "$3" = "--list" ]; then\n'
                f"  printf '%s' '{list_out}'\n"
                f"  exit {list_rc}\n"
                "fi\n"
                f"printf '%s' '{topic_out}'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = dict(os.environ, RUNNER_TEMP=str(tmp_path))
        # GitHub runs a `shell: bash` step as `bash -e -o pipefail {0}`.
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c",
                               _step()["run"]],
                              env=env, capture_output=True, text=True)

    def test_every_topic_printing_passes(self, tmp_path):
        res = self._run(tmp_path, "skill\ncommands\n")
        assert res.returncode == 0, res.stdout + res.stderr

    def test_an_empty_topic_fails(self, tmp_path):
        res = self._run(tmp_path, "skill\n", topic_out="")
        assert res.returncode != 0

    def test_a_failing_list_fails(self, tmp_path):
        res = self._run(tmp_path, "", list_rc=1)
        assert res.returncode != 0, res.stdout + res.stderr
        assert "every agent guide topic prints" not in res.stdout

    def test_an_empty_list_fails(self, tmp_path):
        res = self._run(tmp_path, "")
        assert res.returncode != 0, res.stdout + res.stderr
        assert "every agent guide topic prints" not in res.stdout
