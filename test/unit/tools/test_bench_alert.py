# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`tools/bench_alert.sh alert` must file the alert when several issues are open.

The script runs under `set -euo pipefail` and used to take the first open
issue with `open_issues | head -1`. head exits after one line, so a gh still
writing the next issue number died of SIGPIPE, pipefail failed the assignment,
and `set -e` ended the script before it commented on anything. Two or more
open issues is the duplicate case the script exists to absorb.

These tests drive the real script against a fake `gh` that writes the second
issue number only after a pause, which is what makes the SIGPIPE certain.
"""

import pathlib
import shutil
import subprocess
import textwrap

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
HELPER = REPO_ROOT / "tools" / "bench_alert.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _fake_gh(tmp_path, list_body):
    calls = tmp_path / "calls"
    calls.write_text("")
    fake = tmp_path / "gh"
    fake.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "$*" >> {calls}
        case "$1 $2" in
          "api repos/"*) {list_body} ;;
          "issue comment") exit 0 ;;
          "issue create") echo "https://github.com/o/r/issues/99" ;;
          *) exit 0 ;;
        esac
    """))
    fake.chmod(0o755)
    return calls


def _alert(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("bench is red\n")
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "GH_REPO": "o/r",
           "BENCH_ALERT_RECHECK_SECONDS": "0"}
    return subprocess.run(["bash", str(HELPER), "alert", "Nightly", str(body)],
                          capture_output=True, text=True, env=env, timeout=30, check=False)


def test_several_open_issues_comment_on_the_first(tmp_path):
    calls = _fake_gh(tmp_path, "echo 12; sleep 0.3; echo 11")
    r = _alert(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "commented on open bench-alert issue #12" in r.stdout
    assert "issue comment 12 " in calls.read_text()
    assert "issue create" not in calls.read_text()


def test_one_open_issue_is_commented_on(tmp_path):
    calls = _fake_gh(tmp_path, "echo 12")
    r = _alert(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "issue comment 12 " in calls.read_text()


def test_a_failed_issue_list_still_stops_the_alert(tmp_path):
    # An unreadable list must not read as "no open issue" and file a duplicate.
    calls = _fake_gh(tmp_path, "echo 'HTTP 502' >&2; exit 1")
    r = _alert(tmp_path)
    assert r.returncode != 0
    assert "issue create" not in calls.read_text()
    assert "issue comment" not in calls.read_text()
