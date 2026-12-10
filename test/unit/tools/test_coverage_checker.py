# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Guard the gate that guards test/COVERAGE.md.

`tools/check_coverage_counts.py` decides whether the counts in COVERAGE.md are
a defect, and `--fix` rewrites the file in place. Both of those went untested,
and both were wrong off Linux: seven `test/unit/box/` tests are gated on
`/proc` and `flock(1)`, so on macOS the suite reports 1547 passed / 7 skipped
where a runner reports 1554 / 0. `--fix` wrote the local pair into the table
twice on one branch, each time producing a file that fails the CI job the tool
exists to feed.

These tests pin the rule that resolves it -- a moved skip count off Linux means
the machine differs, not the tree -- and the anchored summary parse that
`FORCE_COLOR` used to break.
"""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load():
    """Import the checker by path: tools/ is a script directory, not a package."""
    path = REPO_ROOT / 'tools' / 'check_coverage_counts.py'
    spec = importlib.util.spec_from_file_location('check_coverage_counts', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = _load()


def counts(passed, skipped=0, xfailed=0):
    return {'passed': passed, 'skipped': skipped, 'xfailed': xfailed}


class TestClassify:
    """The three verdicts a row can get."""

    def test_identical_counts_are_ok_on_every_platform(self):
        row = counts(1554)
        assert checker.classify(row, dict(row), on_linux=True) == 'ok'
        assert checker.classify(row, dict(row), on_linux=False) == 'ok'

    def test_moved_skips_off_linux_are_platform_gated_not_drift(self):
        # The real case: box claims 1554/0, macOS runs 1547/7.
        verdict = checker.classify(counts(1554), counts(1547, skipped=7),
                                   on_linux=False)
        assert verdict == 'platform'

    def test_the_same_divergence_on_linux_is_drift(self):
        # On the platform the table describes there is nothing to excuse.
        verdict = checker.classify(counts(1554), counts(1547, skipped=7),
                                   on_linux=True)
        assert verdict == 'drift'

    def test_a_changed_passed_count_alone_is_drift_off_linux(self):
        # Skips unchanged, so nothing platform-gated can be hiding in it: a
        # developer on macOS still gets told their new tests are uncounted.
        verdict = checker.classify(counts(1200), counts(1211), on_linux=False)
        assert verdict == 'drift'

    def test_xfailed_divergence_is_drift_off_linux(self):
        verdict = checker.classify(counts(1200, xfailed=2),
                                   counts(1200, xfailed=3), on_linux=False)
        assert verdict == 'drift'


class TestGatedTotal:
    """What the total is allowed to assume."""

    def test_platform_rows_contribute_the_table_value(self):
        claimed = {'box': counts(1554), 'cli': counts(1220, xfailed=2)}
        actual = {'box': counts(1547, skipped=7), 'cli': counts(1220, xfailed=2)}
        verdicts = {'box': 'platform', 'cli': 'ok'}
        # 1554 + 1220 -- the machine's 1547 would understate the gate by 7 and
        # fail a total the developer has no way to satisfy locally.
        assert checker.gated_total(claimed, actual, verdicts) == 2774

    def test_drift_rows_contribute_the_measured_value(self):
        claimed = {'cli': counts(1200)}
        actual = {'cli': counts(1211)}
        assert checker.gated_total(claimed, actual, {'cli': 'drift'}) == 1211

    def test_all_ok_totals_the_measured_values(self):
        claimed = {'a': counts(10), 'b': counts(5)}
        assert checker.gated_total(claimed, claimed, {'a': 'ok', 'b': 'ok'}) == 15


class TestSummaryParsing:
    """The summary line is matched anchored, so colour must be off at the source."""

    def test_pytest_is_invoked_with_colour_disabled(self, monkeypatch):
        seen = {}

        class Result:
            returncode = 0
            stderr = ''
            stdout = '1220 passed, 2 xfailed in 16.51s\n'

        def fake_run(cmd, **kwargs):
            seen['cmd'] = cmd
            return Result()

        monkeypatch.setattr(checker.subprocess, 'run', fake_run)
        checker.run_suite(['test/unit/cli/'])
        # FORCE_COLOR in the environment makes pytest colourise a pipe, and the
        # escape prefix defeats the anchored parse below.
        assert '--color=no' in seen['cmd']

    @pytest.mark.parametrize('summary, expected', [
        ('1220 passed, 2 xfailed in 16.51s', counts(1220, xfailed=2)),
        ('1547 passed, 7 skipped in 54.55s', counts(1547, skipped=7)),
        ('105 passed in 3.20s', counts(105)),
        ('79 passed, 4 skipped, 2 warnings in 5.00s', counts(79, skipped=4)),
        # Nothing passed: pytest's summary then leads with the skip or xfail
        # count, and a suite that ran cleanly must not read as unparseable.
        ('4 skipped in 0.10s', counts(0, skipped=4)),
        ('2 xfailed in 0.10s', counts(0, xfailed=2)),
        ('3 skipped, 1 xfailed in 0.10s', counts(0, skipped=3, xfailed=1)),
        ('1 xpassed in 0.10s', counts(0)),
        ('5 deselected in 0.10s', counts(0)),
    ])
    def test_summary_lines_parse(self, monkeypatch, summary, expected):
        class Result:
            returncode = 0
            stderr = ''
            stdout = f'{summary}\n'

        monkeypatch.setattr(checker.subprocess, 'run',
                            lambda cmd, **kwargs: Result())
        assert checker.run_suite(['test/unit/cli/']) == expected

    def test_an_unparseable_summary_is_an_error_not_a_zero(self, monkeypatch):
        # Reporting 0 passed would let --fix wipe a row to nothing.
        class Result:
            returncode = 0
            stderr = ''
            stdout = 'no summary here\n'

        monkeypatch.setattr(checker.subprocess, 'run',
                            lambda cmd, **kwargs: Result())
        with pytest.raises(SystemExit) as excinfo:
            checker.run_suite(['test/unit/cli/'])
        assert excinfo.value.code == 2


class TestSuiteFailureIsClassified:
    """A missing plugin is an environment problem, not a failing suite.

    `--timeout=60` needs pytest-timeout, and nothing a contributor can install
    declares it: `test/requirements-unit.txt` does not mention pytest at all,
    and CI installs the pin inline. So on an environment built from the repo's
    own files, every suite dies at argument parsing and the checker reported
    `suite FAILED`, naming a suite that passes when run by hand. Four fresh
    environments hit it in one day.

    pytest rejects an unrecognized argument before collecting anything, exits
    4, and writes the reason to stderr -- which the checker captured and threw
    away, so the message named a healthy suite with an empty stdout tail
    underneath it.
    """

    @staticmethod
    def _result(returncode, stdout='', stderr=''):
        class Result:
            pass
        Result.returncode = returncode
        Result.stdout = stdout
        Result.stderr = stderr
        return Result()

    def _run(self, monkeypatch, result):
        monkeypatch.setattr(checker.subprocess, 'run',
                            lambda cmd, **kwargs: result)
        with pytest.raises(SystemExit) as excinfo:
            checker.run_suite(['test/unit/cli/'])
        return excinfo.value.code

    def test_a_missing_timeout_plugin_names_the_plugin_not_the_suite(
            self, monkeypatch, capsys):
        # Verbatim from pytest 9 with pytest-timeout absent: stdout is empty
        # and the whole explanation is on stderr.
        result = self._result(
            4,
            stderr=('ERROR: usage: python -m pytest [options] [file_or_dir]\n'
                    'python -m pytest: error: unrecognized arguments: '
                    '--timeout=60\n'),
        )
        code = self._run(monkeypatch, result)
        assert code == 2

        err = capsys.readouterr().err
        assert 'pytest-timeout' in err, (
            'the message must name the missing plugin -- that is the whole '
            f'complaint. Got: {err!r}'
        )
        assert 'pip install' in err, 'and it must say how to install it'
        assert 'suite FAILED' not in err, (
            'the suite is fine and passes when run by hand. Calling it failed '
            'is what sent four people looking at the tests.'
        )

    def test_a_real_suite_failure_still_says_the_suite_failed(
            self, monkeypatch, capsys):
        """The classification must not swallow the case it is narrowing."""
        result = self._result(1, stdout='1 failed, 1219 passed in 16.51s\n')
        assert self._run(monkeypatch, result) == 2

        err = capsys.readouterr().err
        assert 'suite FAILED' in err
        assert 'pytest-timeout' not in err

    def test_a_failing_suite_shows_stderr_as_well_as_stdout(
            self, monkeypatch, capsys):
        """Discarding stderr is what left the old message with nothing under it."""
        result = self._result(1, stdout='collected 0 items\n',
                              stderr='ImportError: no module named lager\n')
        assert self._run(monkeypatch, result) == 2

        err = capsys.readouterr().err
        assert 'ImportError' in err, (
            'a failure explained only on stderr must still reach the reader'
        )


# --- Modes: rows on every PR, counts at release -----------------------------
#
# The run counts and the "(-- N files)" headers moved to the release because
# every branch that added a test edited the same lines, so every merge put
# every other open branch into conflict. These pin that the PR gate (no flags)
# no longer looks at those numbers, and that `--counts` still does.

_MD = """\
## Counts

| Job (status context) | Path | Tests |
|---|---|---:|
| `unit (cli)` | `test/unit/cli/` | {passed} |
| | **Total gated** | **{passed}** |

#### CLI Unit Tests (`test/unit/cli/` -- {files} files)

| File | Covers |
|---|---|
{rows}
"""


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    """A one-suite, one-table repo the checker reads instead of the real one."""
    cli = tmp_path / 'test' / 'unit' / 'cli'
    cli.mkdir(parents=True)
    md = tmp_path / 'test' / 'COVERAGE.md'
    monkeypatch.setattr(checker, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(checker, 'COVERAGE_MD', md)
    monkeypatch.setattr(checker, 'INVENTORY_TABLES', ('test/unit/cli/',))
    monkeypatch.setattr(checker, 'SUITES', {'unit (cli)': ['test/unit/cli/']})

    def write(files, rows, passed=3, header_files=None):
        for f in files:
            (cli / f).write_text('')
        md.write_text(_MD.format(
            passed=passed,
            files=len(files) if header_files is None else header_files,
            rows='\n'.join(f'| `{r}` | something |' for r in rows)))
        return md
    return write


def _no_suite_runs(monkeypatch):
    def boom(paths):
        raise AssertionError(f'the PR gate ran a suite: {paths}')
    monkeypatch.setattr(checker, 'run_suite', boom)


class TestModes:

    def test_default_passes_with_stale_counts_and_header(self, fake_repo, monkeypatch):
        fake_repo(['test_a.py', 'test_b.py'], ['test_a.py', 'test_b.py'],
                  passed=999, header_files=7)
        _no_suite_runs(monkeypatch)
        assert checker.main([]) == 0

    def test_default_fails_on_a_file_with_no_row(self, fake_repo, monkeypatch):
        fake_repo(['test_a.py', 'test_b.py'], ['test_a.py'])
        _no_suite_runs(monkeypatch)
        assert checker.main([]) == 1

    def test_default_fails_on_a_row_for_a_deleted_file(self, fake_repo, monkeypatch):
        fake_repo(['test_a.py'], ['test_a.py', 'test_gone.py'])
        _no_suite_runs(monkeypatch)
        assert checker.main([]) == 1

    def test_default_fix_drops_the_stale_row_and_leaves_the_numbers(
            self, fake_repo, monkeypatch):
        md = fake_repo(['test_a.py'], ['test_a.py', 'test_gone.py'],
                       passed=999, header_files=7)
        _no_suite_runs(monkeypatch)
        assert checker.main(['--fix']) == 0
        text = md.read_text()
        assert 'test_gone.py' not in text
        assert '-- 7 files' in text and '**999**' in text

    def test_files_only_still_checks_the_header(self, fake_repo, monkeypatch):
        fake_repo(['test_a.py'], ['test_a.py'], header_files=7)
        _no_suite_runs(monkeypatch)
        assert checker.main(['--files-only']) == 1

    def test_counts_catches_a_stale_run_count(self, fake_repo, monkeypatch):
        fake_repo(['test_a.py'], ['test_a.py'], passed=3)
        monkeypatch.setattr(checker, 'run_suite', lambda paths: counts(4))
        assert checker.main(['--counts']) == 1

    def test_counts_fix_rewrites_the_numbers(self, fake_repo, monkeypatch):
        md = fake_repo(['test_a.py'], ['test_a.py'], passed=3, header_files=7)
        monkeypatch.setattr(checker, 'run_suite', lambda paths: counts(4))
        assert checker.main(['--counts', '--fix']) == 0
        text = md.read_text()
        assert '| 4 |' in text and '**4**' in text and '-- 1 file)' in text

    def test_counts_fix_rewrites_the_drifted_row_when_another_row_has_the_same_cell(
            self, fake_repo, monkeypatch):
        # Two suites whose table cells read the same. Only the second one
        # drifted, so only its row may change; the first must keep its number.
        md = fake_repo(['test_a.py'], ['test_a.py'], passed=3)
        md.write_text(md.read_text().replace(
            '| `unit (cli)` | `test/unit/cli/` | 3 |\n',
            '| `unit (cli)` | `test/unit/cli/` | 3 |\n'
            '| `unit (blufi)` | `test/unit/blufi/` | 3 |\n').replace(
            '**3**', '**6**'))
        monkeypatch.setattr(checker, 'SUITES', {
            'unit (cli)': ['test/unit/cli/'],
            'unit (blufi)': ['test/unit/blufi/'],
        })
        monkeypatch.setattr(
            checker, 'run_suite',
            lambda paths: counts(4 if paths == ['test/unit/blufi/'] else 3))
        assert checker.main(['--counts', '--fix']) == 0
        text = md.read_text()
        assert '| `unit (cli)` | `test/unit/cli/` | 3 |' in text
        assert '| `unit (blufi)` | `test/unit/blufi/` | 4 |' in text
        assert '**7**' in text
        # The rewritten table now passes the check it was rewritten for.
        assert checker.main(['--counts']) == 0

    def test_counts_fix_rewrites_a_padded_total_row(self, fake_repo, monkeypatch):
        # A column-aligned table pads the total cell. The checker reads that
        # row, so --fix must rewrite it too, not report success and leave the
        # stale total for the next run to fail on.
        md = fake_repo(['test_a.py'], ['test_a.py'], passed=3)
        md.write_text(md.read_text().replace(
            '| | **Total gated** | **3** |',
            '|  | **Total gated**  |  **3** |'))
        monkeypatch.setattr(checker, 'run_suite', lambda paths: counts(4))
        assert checker.main(['--counts', '--fix']) == 0
        assert '**4**' in md.read_text()
        assert checker.main(['--counts']) == 0


# --- .mintignore coverage (#530) -------------------------------------------
#
# Mintlify builds every .md and .mdx under docs/, so a page absent from
# docs.json is published and simply missing from the navigation. Four were
# live on the site while a CI comment called them unpublished.

def _covered(rel, pattern):
    from tools.check_docs import _covered_by
    import pathlib
    return _covered_by(pathlib.PurePosixPath(rel), pattern)


def test_an_anchored_directory_rule_stays_in_the_docs_root():
    """The trap this rule exists to avoid.

    Unanchored, `reference/` also matches docs/source/reference/ -- the
    published CLI, Python, Rust and MCP reference. Excluding that unpublishes
    a few hundred pages, and the unlisted check stays green because they are
    excluded rather than unlisted. `mint broken-links` reported 54 broken
    links across 20 pages before the rules were anchored.
    """
    assert _covered('reference/gateway-auth-contract.md', '/reference/')
    assert not _covered('source/reference/cli/overview.mdx', '/reference/')


def test_an_unanchored_directory_rule_reaches_further():
    """Kept as the contrast, so the anchoring above is not mistaken for noise."""
    assert _covered('source/reference/cli/overview.mdx', 'reference/')


def test_an_anchored_file_rule_matches_only_that_file():
    assert _covered('STYLE.md', '/STYLE.md')
    assert not _covered('source/getting-started/STYLE.md', '/STYLE.md')


def test_an_anchored_glob_does_not_cross_a_directory():
    """A `*` in an anchored rule matches within one path component.

    `/*.md` means the Markdown files in docs/ itself. Matched as one string,
    `*` also matched `/`, so the rule excluded every .md under docs/ and the
    unlisted check stayed green for all of them.
    """
    assert _covered('STYLE.md', '/*.md')
    assert not _covered('source/getting-started/install.md', '/*.md')
    assert _covered('source/notes.mdx', '/source/*.mdx')
    assert not _covered('source/reference/cli/overview.mdx', '/source/*.mdx')


def test_a_slash_in_the_middle_anchors_a_rule():
    """gitignore rules: a separator anywhere but the end anchors the rule.

    `reference/notes.md` excludes docs/reference/notes.md only. Matched with
    Path.match, which anchors at the right, it also covered
    source/reference/notes.md -- a page Mintlify publishes -- so the unlisted
    check passed it as excluded.
    """
    assert _covered('reference/notes.md', 'reference/notes.md')
    assert not _covered('source/reference/notes.md', 'reference/notes.md')
    assert _covered('reference/cli/a.md', 'reference/cli/')
    assert not _covered('source/reference/cli/overview.mdx', 'reference/cli/')
    # No middle slash: still matches at any depth, as gitignore does.
    assert _covered('source/getting-started/STYLE.md', 'STYLE.md')


def test_an_anchored_double_star_is_not_understood():
    """`**` crosses directories under gitignore rules; matching it one component
    at a time would cover only some depths. Reported as not covering, so the
    page is named for review instead of half-exempted."""
    assert not _covered('source/a/b/notes.md', '/source/**/*.md')
    assert not _covered('source/a/notes.md', '/source/**/*.md')


def test_the_shipped_rules_exclude_the_notes_and_nothing_else():
    from tools.check_docs import mintignore_patterns
    rules = mintignore_patterns()
    assert rules, '.mintignore has no rules'
    assert all(r.startswith('/') for r in rules), \
        'every rule is anchored, or it can reach into source/'
    for published in ('source/reference/cli/overview.mdx',
                      'source/getting-started/overview.mdx'):
        assert not any(_covered(published, r) for r in rules), published
    for note in ('STYLE.md', 'TRANSLATION.md',
                 'reference/gateway-auth-contract.md'):
        assert any(_covered(note, r) for r in rules), note
