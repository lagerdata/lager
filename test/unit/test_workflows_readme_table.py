# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`.github/workflows/README.md` lists every workflow file, under its sidebar name.

The README says it lists every workflow, and CONTRIBUTING.md sends readers to
it for that. `lager-rs-api-check.yml` ("Release: lager-rs API check") ran on
each release tag with no row in the table, so a reader of the table could not
know that a tag push also opens issues in another repository.
"""

import pathlib
import re

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
README = WORKFLOWS / "README.md"

_ROW = re.compile(r"^\|\s*`([^`]+\.ya?ml)`\s*\|\s*([^|]+?)\s*\|")


def _readme_rows():
    rows = {}
    for line in README.read_text(encoding="utf-8").splitlines():
        m = _ROW.match(line)
        if m:
            rows[m.group(1)] = m.group(2)
    return rows


def _workflows():
    return {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))["name"]
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
    }


def test_every_workflow_file_has_a_readme_row():
    missing = sorted(set(_workflows()) - set(_readme_rows()))
    assert not missing, f"workflows with no row in {README.name}: {missing}"


def test_every_readme_row_names_an_existing_workflow():
    stale = sorted(set(_readme_rows()) - set(_workflows()))
    assert not stale, f"{README.name} rows for workflow files that do not exist: {stale}"


def test_readme_sidebar_names_match_the_workflow_names():
    rows = _readme_rows()
    wrong = {
        name: (rows[name], declared)
        for name, declared in _workflows().items()
        if name in rows and rows[name] != declared
    }
    assert not wrong, f"README sidebar name != workflow `name:` (readme, workflow): {wrong}"
