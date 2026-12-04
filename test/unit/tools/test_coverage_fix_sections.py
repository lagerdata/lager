# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`check_coverage_counts.py --fix` removes a stale row only from its own table.

Rows are compared with disk per section, but the fix used to drop every row
whose basename was stale ANYWHERE. A file moved from test/unit/box/ to
test/unit/cli/ leaves a stale row in the box table and a correct one in the
cli table; `--fix` deleted both, and the next run then failed on the cli file
having no row.
"""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load():
    path = REPO_ROOT / 'tools' / 'check_coverage_counts.py'
    spec = importlib.util.spec_from_file_location('check_coverage_counts_fix', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = _load()

_MD = """\
#### Box Unit Tests (`test/unit/box/` -- 1 file)

| File | Covers |
|---|---|
| `test_kept.py` | stays |
| `test_moved.py` | moved away from here |

#### CLI Unit Tests (`test/unit/cli/` -- 1 file)

| File | Covers |
|---|---|
| `test_moved.py` | moved here |
"""


def test_fix_keeps_the_row_in_the_section_where_the_file_still_is(
        tmp_path, monkeypatch):
    (tmp_path / 'test' / 'unit' / 'box').mkdir(parents=True)
    (tmp_path / 'test' / 'unit' / 'cli').mkdir(parents=True)
    (tmp_path / 'test' / 'unit' / 'box' / 'test_kept.py').write_text('')
    (tmp_path / 'test' / 'unit' / 'cli' / 'test_moved.py').write_text('')
    monkeypatch.setattr(checker, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(checker, 'INVENTORY_TABLES',
                        ('test/unit/box/', 'test/unit/cli/'))

    bad, missing, fixed = checker.check_table_inventory(_MD, fix=True)
    assert bad == ['test/unit/box/']
    assert missing == 0

    assert '| `test_moved.py` | moved away from here |' not in fixed
    assert '| `test_moved.py` | moved here |' in fixed

    bad, missing, _ = checker.check_table_inventory(fixed, fix=False)
    assert bad == [] and missing == 0
