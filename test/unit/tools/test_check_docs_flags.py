# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""tools/check_docs.py: which option declarations the flags check reads."""

import pytest

from tools import check_docs


def _flags(tmp_path, text):
    page = tmp_path / 'page.mdx'
    page.write_text(text)
    return check_docs.lager_flags_in(page)


@pytest.mark.parametrize('line', [
    '| `--stale` | Removed option |',
    '- `--stale` - Removed option',
    # The short spelling first. Real pages declare options this way
    # (uart, debug, nets, watt), and a removed long flag on such a row
    # must still be reported.
    '| `-s` / `--stale` | Removed option |',
    '| `-s, --stale FLOAT` | Removed option |',
    '- `-s`, `--stale TEXT` - Removed option',
    '- `-s, --stale` - Removed option',
])
def test_declaration_rows_are_read(tmp_path, line):
    assert '--stale' in _flags(tmp_path, f'## Options\n\n{line}\n')


@pytest.mark.parametrize('text', [
    # Prose and examples are quotation, not declaration (trap 4).
    'Run `pip install --upgrade lager-cli` first.\n',
    '```bash\n| `-s` / `--upgrade` | inside a fence |\n```\n',
    # A plain bullet whose code span is not an option.
    '- `-` alone is not an option, nor is --upgrade here\n',
])
def test_quotation_is_not_read(tmp_path, text):
    assert _flags(tmp_path, text) == set()
