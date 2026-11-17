# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""tools/gen_agent_commands.py: the agent skill's command reference.

The reference is generated from the click tree and the safety table, so the
skill cannot describe a command that is gone or call an unclassified command
safe. These tests pin that it is deterministic, that the bundled copy is
current, and that both kinds of table drift fail.
"""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope='module')
def gen():
    path = REPO_ROOT / 'tools' / 'gen_agent_commands.py'
    spec = importlib.util.spec_from_file_location('gen_agent_commands', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_output_is_deterministic(gen):
    first, problems = gen.render()
    second, _ = gen.render()
    assert problems == []
    assert first == second


def test_bundled_reference_is_current(gen):
    text, _ = gen.render()
    assert gen.OUT.read_text() == text, 'run: python tools/gen_agent_commands.py'


def test_every_line_carries_a_safety_class(gen):
    text, _ = gen.render()
    lines = [line for line in text.splitlines() if line.startswith('- `lager ')]
    assert len(lines) > 300
    for line in lines:
        assert any(f'**{cls}**' in line for cls in ('read', 'actuate', 'admin', 'interactive')), line


def test_known_classes(gen):
    text, _ = gen.render()
    assert '`lager supply [NET_NAME] enable` · **actuate**' in text
    assert '`lager hello` · **read** · JSON' in text
    assert '`lager nets [NET_NAME] tui`' not in text  # nets takes no net name
    assert '`lager nets tui` · **interactive**' in text


def test_an_unclassified_command_fails(gen, monkeypatch):
    from cli.agent import safety
    trimmed = dict(safety.SAFETY)
    del trimmed['supply enable']
    monkeypatch.setattr(safety, 'SAFETY', trimmed)
    _, problems = gen.render()
    assert problems == ['unclassified command: lager supply enable -- add it to cli/agent/safety.py']


def test_a_stale_table_entry_fails(gen, monkeypatch):
    from cli.agent import safety
    monkeypatch.setattr(safety, 'SAFETY', {**safety.SAFETY, 'supply explode': 'actuate'})
    _, problems = gen.render()
    assert problems == ['cli/agent/safety.py names a command that does not exist: lager supply explode']


def test_check_mode(gen, monkeypatch, tmp_path, capsys):
    assert gen.main(['--check']) == 0
    stale = tmp_path / 'commands.md'
    stale.write_text('old\n')
    monkeypatch.setattr(gen, 'OUT', stale)
    monkeypatch.setattr(gen, 'REPO', tmp_path)
    assert gen.main(['--check']) == 1
    assert 'out of date' in capsys.readouterr().err


def test_a_path_is_classified_once():
    from cli.agent import safety
    with pytest.raises(ValueError, match='classified twice'):
        safety._paths  # noqa: B018 - the table builds at import; rebuild with a duplicate
        orig = safety._READ
        try:
            safety._READ = orig + ['supply enable']
            safety._build()
        finally:
            safety._READ = orig
