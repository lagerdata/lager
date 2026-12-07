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

`release-validation.yml` builds the bytes that are uploaded to PyPI and claims
the same artifact proof as the packaging gate, but it had neither this step
nor the LICENSE and NOTICE check. A tag could stage a wheel that the gate would
have refused. Both workflows are held to the same steps here.
"""

import os
import pathlib
import shutil
import stat
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
WORKFLOWS = ["packaging.yml", "release-validation.yml"]
STEP = "The wheel and sdist ship the agent guide"
LICENSE_STEP = "The wheel and sdist ship LICENSE and NOTICE"


def _step(workflow="packaging.yml", name=STEP):
    path = WORKFLOWS_DIR / workflow
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job.get("steps") or []:
            if step.get("name") == name:
                return step
    raise AssertionError(f"{workflow} has no '{name}' step")


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_the_step_runs_under_bash(workflow):
    assert _step(workflow).get("shell") == "bash"


def test_release_validation_runs_the_same_agent_guide_check():
    assert (_step("release-validation.yml")["run"]
            == _step("packaging.yml")["run"])


def test_release_validation_runs_the_same_license_check():
    gate = _step("packaging.yml", LICENSE_STEP)
    release = _step("release-validation.yml", LICENSE_STEP)
    assert release.get("shell") == "bash"
    # The gate builds into $RUNNER_TEMP/dist, the release into ./dist.
    assert (release["run"]
            == gate["run"].replace('"$RUNNER_TEMP"/dist', "dist"))


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("workflow", WORKFLOWS)
class TestStep:
    @pytest.fixture(autouse=True)
    def _workflow(self, workflow):
        self.workflow = workflow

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
                               _step(self.workflow)["run"]],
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
