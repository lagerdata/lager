# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Guard tools/check_ste.py --update-baseline.

The baseline is rewritten from whatever `scan()` returns after the --only and
--path filters, so a filtered rewrite used to drop the budget of every file and
rule outside the filter, and the next full run then failed on those files.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load():
    """Import the tool by path: tools/ is a script directory, not a package."""
    path = REPO_ROOT / 'tools' / 'check_ste.py'
    spec = importlib.util.spec_from_file_location('check_ste', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load()

BASELINE = {
    'docs/source/a.mdx': {'modals': 1, 'length': 1},
    'docs/source/b.mdx': {'tense': 3},
}


@pytest.fixture
def fake_tree(tmp_path, monkeypatch):
    baseline = tmp_path / 'ste_baseline.json'
    baseline.write_text(json.dumps(BASELINE, indent=2, sort_keys=True) + '\n')
    monkeypatch.setattr(tool, 'BASELINE', baseline)

    def scan():
        v = tool.Violation
        return {
            'docs/source/a.mdx': [v('docs/source/a.mdx', 1, 'modals', 'x'),
                                  v('docs/source/a.mdx', 2, 'length', 'x')],
            'docs/source/b.mdx': [v('docs/source/b.mdx', 1, 'tense', 'x'),
                                  v('docs/source/b.mdx', 2, 'tense', 'x'),
                                  v('docs/source/b.mdx', 3, 'tense', 'x')],
        }

    monkeypatch.setattr(tool, 'scan', scan)
    return baseline


def _main(monkeypatch, *args):
    monkeypatch.setattr(sys, 'argv', ['check_ste.py', *args])
    return tool.main()


@pytest.mark.parametrize('args', [
    ('--update-baseline', '--path', 'docs/source/a.mdx'),
    ('--update-baseline', '--only', 'modals'),
])
def test_filtered_update_baseline_is_refused_and_keeps_the_file(
        fake_tree, monkeypatch, args):
    before = fake_tree.read_text()
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, *args)
    assert exc.value.code == 2
    assert fake_tree.read_text() == before


def test_unfiltered_update_baseline_rewrites_from_the_whole_tree(
        fake_tree, monkeypatch):
    assert _main(monkeypatch, '--update-baseline') == 0
    assert json.loads(fake_tree.read_text()) == BASELINE
    assert _main(monkeypatch) == 0


# The abbreviation mask hides the period of `e.g.`, `vs.`, `St.` and the rest
# so that the splitter does not end a sentence there. It used to match those
# strings anywhere, also at the end of a longer word (`devs.` contains `vs.`),
# so the period that ended such a word was hidden and two sentences were
# counted as one.
@pytest.mark.parametrize('text', [
    'Ask the devs. Then run the tests again.',
    'Set up the envs. Then run the tests again.',
    'Read the ToDr. Then run the tests again.',
    'Open the BeSt. Then run the tests again.',
])
def test_abbreviation_inside_a_word_does_not_hide_a_sentence_end(text):
    sentences = [s for _, s in tool.split_sentences(text)]
    assert sentences == [text.split('. ', 1)[0] + '.', 'Then run the tests again.']


@pytest.mark.parametrize('text', [
    'Use a box, e.g. the bench box, for this test.',
    'Compare A vs. B on the bench.',
    'See (cf. the guide) for this test.',
])
def test_a_real_abbreviation_still_does_not_end_a_sentence(text):
    assert [s for _, s in tool.split_sentences(text)] == [text]


# `1)` starts a list item as surely as `1.` does: the paragraph splitter
# already treats both as a new item. The marker strip only knew `1.`, so a
# `1)` item kept its marker and counted it as a word against the length cap.
@pytest.mark.parametrize('marker', ['-', '*', '+', '1.', '1)', '12)'])
def test_every_list_marker_is_stripped(marker):
    assert tool.clean_inline(f'{marker} Run the test.') == 'Run the test.'


# Whether a page is procedural (the tighter sentence cap) is a property of
# where it sits in the repository. scan() read it from the ABSOLUTE path, so a
# checkout under any directory named `getting-started` held every page to the
# procedural cap, and the same tree passed or failed depending on where it
# was cloned.
# 22 words: over the procedural cap of 20, under the descriptive cap of 25.
LONG_SENTENCE = ('Run the command on the box and read the result on the screen '
                 'before you start the next part of the test.')


@pytest.mark.parametrize('parent', ['getting-started', 'work'])
def test_the_checkout_location_does_not_make_a_page_procedural(
        tmp_path, monkeypatch, parent):
    assert len(LONG_SENTENCE.split()) == 22
    repo = tmp_path / parent / 'lager'
    source = repo / 'docs' / 'source'
    (source / 'reference').mkdir(parents=True)
    (source / 'getting-started').mkdir(parents=True)
    (source / 'reference' / 'page.mdx').write_text(LONG_SENTENCE + '\n')
    (source / 'getting-started' / 'page.mdx').write_text(LONG_SENTENCE + '\n')
    monkeypatch.setattr(tool, 'REPO', repo)
    monkeypatch.setattr(tool, 'SOURCE', source)
    monkeypatch.setattr(tool, 'ROOT_PROSE', [])

    found = {rel: [v.rule for v in vs] for rel, vs in tool.scan().items()}

    assert 'length' in found.get('docs/source/getting-started/page.mdx', [])
    assert 'length' not in found.get('docs/source/reference/page.mdx', [])


# A fence closes only on a line of the same character, at least as long, with
# no info string. prose_paragraphs() flipped on every ``` or ~~~ line, so a
# ```` block that shows a ``` sample, or a ``` line inside a ~~~ block, ended
# the fence early and the code after it was checked as prose.
@pytest.mark.parametrize('text', [
    '````md\n```bash\nyou should run this\n```\n````\n',
    '~~~\n```\nyou should run this\n~~~\n',
])
def test_a_nested_fence_does_not_end_the_outer_one(text):
    assert list(tool.prose_paragraphs(text, is_mdx=True)) == []


# --list-files feeds mechanical sweeps. It used to ignore --path, so a sweep
# scoped with --path edited every file in scope, not only the ones under it.
def test_list_files_honours_path(monkeypatch, capsys):
    monkeypatch.setattr(tool, 'markdown_targets',
                        lambda: [('docs/source/a.mdx', None), ('README.md', None)])
    monkeypatch.setattr(tool, 'code_targets',
                        lambda: [('cli/main.py', None), ('box/lager/x.py', None)])
    assert _main(monkeypatch, '--list-files', '--path', 'cli/') == 0
    assert capsys.readouterr().out.split() == ['cli/main.py']
    assert _main(monkeypatch, '--list-files') == 0
    assert capsys.readouterr().out.split() == [
        'docs/source/a.mdx', 'README.md', 'cli/main.py', 'box/lager/x.py']
