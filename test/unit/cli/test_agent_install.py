# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager agent`: install, update, remove and inspect the agent guide.

What has to hold, because it writes into the user's repository and home:

* install is idempotent, and an update replaces only what lager wrote;
* a file the user edited is never overwritten or removed without --force,
  and the command exits 1 so a script notices;
* a directory or rule lager did not write is refused;
* text around the lager block in AGENTS.md is never touched;
* `guide` prints every topic from the installed package.
"""

import json

import pytest
from click.testing import CliRunner

from cli import exit_codes
from cli.agent import install as ai
from cli.commands.utility.agent import agent


@pytest.fixture
def where(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    (root / '.git').mkdir(parents=True)
    (root / 'sub').mkdir()
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.chdir(root / 'sub')
    return root, home


def _run(*argv):
    return CliRunner().invoke(agent, list(argv), catch_exceptions=False)


def _actions(result):
    return {(a['path'].rsplit('/repo/', 1)[-1], a['action'])
            for a in json.loads(result.stdout)['actions']}


# ---------------------------------------------------------------------------
# claude: the skill directory
# ---------------------------------------------------------------------------

def test_install_writes_the_skill_at_the_git_root(where):
    root, _ = where
    result = _run('install', '--json')
    assert result.exit_code == 0, result.output
    skill = root / '.claude' / 'skills' / 'lager'
    for rel in ai.SKILL_FILES:
        assert (skill / rel).read_text() == ai.bundled(f'skill/lager/{rel}')
    manifest = json.loads((skill / ai.MANIFEST).read_text())
    assert set(manifest['files']) == set(ai.SKILL_FILES)
    assert manifest['cli_version']
    assert (root / 'sub' / '.claude').exists() is False


def test_skill_frontmatter_is_valid():
    text = ai.bundled('skill/lager/SKILL.md')
    assert text.startswith('---\nname: lager\ndescription: ')
    assert '\n---\n' in text[4:]


def test_install_twice_changes_nothing(where):
    _run('install')
    result = _run('install', '--json')
    assert result.exit_code == 0
    assert {a for _, a in _actions(result)} == {'unchanged'}


def test_an_edited_file_is_kept_and_exits_1(where):
    root, _ = where
    _run('install')
    skill = root / '.claude' / 'skills' / 'lager' / 'SKILL.md'
    skill.write_text(skill.read_text() + '\nOur bench rule.\n')
    result = _run('install')
    assert result.exit_code == exit_codes.FAILURE
    assert 'skipped (modified)' in result.output
    assert skill.read_text().endswith('Our bench rule.\n')
    # The edit stays protected on the next run too.
    assert _run('install').exit_code == exit_codes.FAILURE
    result = _run('install', '--force')
    assert result.exit_code == 0
    assert 'Our bench rule.' not in skill.read_text()


def test_an_out_of_date_unedited_file_is_updated(where):
    root, _ = where
    _run('install')
    skill_dir = root / '.claude' / 'skills' / 'lager'
    old = 'an older release wrote this\n'
    (skill_dir / 'SKILL.md').write_text(old)
    manifest = json.loads((skill_dir / ai.MANIFEST).read_text())
    manifest['files']['SKILL.md'] = ai._sha(old)
    (skill_dir / ai.MANIFEST).write_text(json.dumps(manifest))
    result = _run('install', '--json')
    assert result.exit_code == 0
    assert ('.claude/skills/lager/SKILL.md', 'updated') in _actions(result)


def test_a_skill_directory_lager_did_not_write_is_refused(where):
    root, _ = where
    mine = root / '.claude' / 'skills' / 'lager'
    mine.mkdir(parents=True)
    (mine / 'SKILL.md').write_text('my own lager skill\n')
    result = _run('install')
    assert result.exit_code == exit_codes.FAILURE
    assert 'refused' in result.output
    assert (mine / 'SKILL.md').read_text() == 'my own lager skill\n'


def test_uninstall_removes_only_what_lager_wrote(where):
    root, _ = where
    _run('install')
    skill_dir = root / '.claude' / 'skills' / 'lager'
    (skill_dir / 'notes.md').write_text('mine\n')
    result = _run('uninstall')
    assert result.exit_code == 0
    assert (skill_dir / 'notes.md').read_text() == 'mine\n'
    assert not (skill_dir / 'SKILL.md').exists()
    assert not (skill_dir / ai.MANIFEST).exists()


def test_uninstall_keeps_an_edited_file(where):
    root, _ = where
    _run('install')
    skill = root / '.claude' / 'skills' / 'lager' / 'SKILL.md'
    skill.write_text('edited\n')
    result = _run('uninstall')
    assert result.exit_code == exit_codes.FAILURE
    assert skill.read_text() == 'edited\n'
    assert _run('uninstall', '--force').exit_code == 0
    assert not skill.exists()


def test_user_scope_goes_to_home(where):
    _, home = where
    assert _run('install', '--scope', 'user').exit_code == 0
    assert (home / '.claude' / 'skills' / 'lager' / 'SKILL.md').exists()


# ---------------------------------------------------------------------------
# codex: the AGENTS.md block
# ---------------------------------------------------------------------------

def test_agents_block_keeps_the_rest_of_the_file(where):
    root, _ = where
    agents = root / 'AGENTS.md'
    agents.write_text('# Project\n\nOur rules.\n')
    assert _run('install', '--target', 'codex').exit_code == 0
    text = agents.read_text()
    assert text.startswith('# Project\n\nOur rules.\n\n<!-- BEGIN lager-cli agent guide v')
    assert ai.bundled('templates/agents_block.md') in text
    assert _run('install', '--target', 'codex').exit_code == 0
    assert agents.read_text() == text                      # idempotent
    agents.write_text(text + '\nMore of ours.\n')
    assert _run('uninstall', '--target', 'codex').exit_code == 0
    assert agents.read_text() == '# Project\n\nOur rules.\n\nMore of ours.\n'


def test_agents_file_lager_created_is_removed_whole(where):
    root, _ = where
    _run('install', '--target', 'codex')
    _run('uninstall', '--target', 'codex')
    assert not (root / 'AGENTS.md').exists()


def test_an_edited_agents_block_is_kept(where):
    root, _ = where
    _run('install', '--target', 'codex')
    agents = root / 'AGENTS.md'
    agents.write_text(agents.read_text().replace('Lager hardware benches', 'Our benches'))
    assert _run('install', '--target', 'codex').exit_code == exit_codes.FAILURE
    assert _run('uninstall', '--target', 'codex').exit_code == exit_codes.FAILURE
    assert 'Our benches' in agents.read_text()


def test_codex_user_scope(where):
    _, home = where
    assert _run('install', '--target', 'codex', '--scope', 'user').exit_code == 0
    assert 'lager-cli agent guide' in (home / '.codex' / 'AGENTS.md').read_text()


# ---------------------------------------------------------------------------
# cursor: the rule
# ---------------------------------------------------------------------------

def test_cursor_rule(where):
    root, _ = where
    assert _run('install', '--target', 'cursor').exit_code == 0
    rule = (root / '.cursor' / 'rules' / 'lager.mdc').read_text()
    assert rule.startswith('---\ndescription: Rules and commands for the `lager` CLI')
    assert 'alwaysApply: false' in rule
    assert '## Safety' in rule
    assert 'name: lager' not in rule          # the skill's own frontmatter is dropped


def test_cursor_has_no_user_scope(where):
    result = _run('install', '--target', 'cursor', '--scope', 'user')
    assert result.exit_code == exit_codes.NOT_SUPPORTED


def test_a_cursor_rule_lager_did_not_write_is_refused(where):
    root, _ = where
    rule = root / '.cursor' / 'rules' / 'lager.mdc'
    rule.parent.mkdir(parents=True)
    rule.write_text('---\ndescription: ours\n---\nOur rule.\n')
    assert _run('install', '--target', 'cursor').exit_code == exit_codes.FAILURE
    assert _run('uninstall', '--target', 'cursor').exit_code == exit_codes.FAILURE
    assert rule.read_text().endswith('Our rule.\n')


def test_all_with_user_scope_skips_cursor(where):
    result = _run('install', '--target', 'all', '--scope', 'user', '--json')
    assert result.exit_code == 0
    paths = [p for p, _ in _actions(result)]
    assert not any('.cursor' in p for p in paths)
    assert any(p.endswith('.codex/AGENTS.md') for p in paths)


# ---------------------------------------------------------------------------
# status and guide
# ---------------------------------------------------------------------------

def test_status(where):
    _run('install', '--target', 'all')
    body = json.loads(_run('status', '--json').stdout)
    project = {e['target']: e for e in body['installs'] if e['scope'] == 'project'}
    assert all(project[t]['installed'] and project[t]['current'] for t in ('claude', 'codex', 'cursor'))
    root, _ = where
    skill = root / '.claude' / 'skills' / 'lager' / 'SKILL.md'
    skill.write_text('edited\n')
    body = json.loads(_run('status', '--json').stdout)
    claude = next(e for e in body['installs'] if e['target'] == 'claude' and e['scope'] == 'project')
    assert claude['modified'] == ['SKILL.md']
    assert claude['current'] is True       # the files lager still owns match


def test_status_when_nothing_is_installed(where):
    result = _run('status')
    assert 'not installed' in result.output


@pytest.mark.parametrize('topic', sorted(ai.TOPICS))
def test_every_guide_topic_prints(topic):
    result = _run('guide', '--topic', topic)
    assert result.exit_code == 0
    assert len(result.output) > 200


def test_guide_skill_drops_the_frontmatter():
    out = _run('guide').output
    assert out.startswith('# Lager')


def test_guide_list():
    assert _run('guide', '--list').output.split() == sorted(ai.TOPICS)


# ---------------------------------------------------------------------------
# claude: the short rules in CLAUDE.md, read at the start of every session
# ---------------------------------------------------------------------------

def test_claude_install_puts_the_rules_in_claude_md(where):
    root, _ = where
    assert _run('install', '--target', 'claude').exit_code == 0
    text = (root / '.claude' / 'CLAUDE.md').read_text()
    assert ai.bundled('templates/agents_block.md') in text
    assert not (root / 'CLAUDE.md').exists()


def test_claude_md_keeps_the_user_text_and_uninstall_takes_only_the_block(where):
    root, _ = where
    claude_md = root / '.claude' / 'CLAUDE.md'
    claude_md.parent.mkdir()
    claude_md.write_text('# Our project\n\nUse the staging bench.\n')
    _run('install', '--target', 'claude')
    assert claude_md.read_text().startswith('# Our project\n\nUse the staging bench.\n')
    _run('uninstall', '--target', 'claude')
    assert claude_md.read_text() == '# Our project\n\nUse the staging bench.\n'


def test_claude_user_scope_writes_home_claude_md(where):
    _, home = where
    assert _run('install', '--target', 'claude', '--scope', 'user').exit_code == 0
    assert 'Lager hardware benches' in (home / '.claude' / 'CLAUDE.md').read_text()


@pytest.mark.parametrize('rule', [
    'needs its own approval',
    'ask even when the human',
    'say so and stop',
    'its scan can write to',
    'in their own shell',
])
def test_the_always_loaded_block_carries_the_bench_rules(rule):
    assert rule in ' '.join(ai.bundled('templates/agents_block.md').split())
