# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Guard tools/check_docs.py --only notes against release-notes page names.

The notes check sorts versions by splitting them on dots and parsing each part
as an int. A release-notes page not named vX.Y.Z (a pre-release page, an index
page) used to end the check with a ValueError traceback instead of a finding.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load():
    """Import the tool by path: tools/ is a script directory, not a package."""
    path = REPO_ROOT / 'tools' / 'check_docs.py'
    spec = importlib.util.spec_from_file_location('check_docs', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load()


@pytest.fixture
def fake_tree(tmp_path, monkeypatch):
    docs = tmp_path / 'docs'
    source = docs / 'source'
    notes = source / 'release-notes'
    notes.mkdir(parents=True)
    (docs / 'changelog').mkdir()
    changelog = tmp_path / 'CHANGELOG.md'
    changelog.write_text('# Changelog\n\n## [Unreleased]\n\n## [0.2.0] - 2026-01-02\n\n'
                         '## [0.1.0] - 2026-01-01\n')
    (notes / 'v0.1.0.mdx').write_text('notes\n')
    (notes / 'v0.2.0.mdx').write_text('notes\n')
    (notes / '_template.mdx').write_text('partial\n')
    monkeypatch.setattr(tool, 'REPO', tmp_path)
    monkeypatch.setattr(tool, 'DOCS', docs)
    monkeypatch.setattr(tool, 'SOURCE', source)
    monkeypatch.setattr(tool, 'CHANGELOG', changelog)
    monkeypatch.setattr(tool, 'CHANGELOG_ARCHIVE', docs / 'changelog')
    monkeypatch.setattr(sys, 'argv', ['check_docs.py', '--only', 'notes'])
    return notes


def test_matching_tree_passes(fake_tree, capsys):
    assert tool.main() == 0


@pytest.mark.parametrize('name', ['v0.3.0-rc1.mdx', 'index.mdx'])
def test_page_not_named_for_a_version_is_reported(fake_tree, capsys, name):
    (fake_tree / name).write_text('notes\n')
    assert tool.main() == 1
    err = capsys.readouterr().err
    assert f'release-notes page {name} is not named vX.Y.Z' in err
