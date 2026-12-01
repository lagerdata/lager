# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.agent.install

    Install, update, remove and inspect the lager agent guide.

    The guide is bundled in this package, so what it says always matches the
    installed CLI. Three targets read it:

    * ``claude`` -- a skill directory, ``.claude/skills/lager/`` (project) or
      ``~/.claude/skills/lager/`` (user), the open Agent Skills layout, and
      the short rules as a managed block in the ``CLAUDE.md`` beside it.
    * ``codex``  -- a managed block in ``AGENTS.md`` (project) or
      ``~/.codex/AGENTS.md`` (user). Other agents that read AGENTS.md see it.
    * ``cursor`` -- a rule, ``.cursor/rules/lager.mdc`` (project only).

    Nothing is ever overwritten or removed that the user changed:

    * A skill directory has a manifest, ``.lager-agent.json``, with the hash
      of each file lager wrote. A file whose hash no longer matches was edited
      and is left alone unless ``force``. A directory with no manifest is not
      lager's and is refused unless ``force``.
    * A block in AGENTS.md and the Cursor rule carry a marker with the hash of
      their body; an edited body is left alone the same way. Text outside the
      block is never touched.

    The manifest and markers travel with the files, so a project install
    committed to a repository still updates cleanly on another machine.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

TARGETS = ('claude', 'codex', 'cursor')
SCOPES = ('project', 'user')

SKILL_FILES = (
    'SKILL.md',
    'references/commands.md',
    'references/python-api.md',
    'references/troubleshooting.md',
)
MANIFEST = '.lager-agent.json'

TOPICS = {
    'skill': 'skill/lager/SKILL.md',
    'commands': 'skill/lager/references/commands.md',
    'python-api': 'skill/lager/references/python-api.md',
    'troubleshooting': 'skill/lager/references/troubleshooting.md',
    'agents': 'templates/agents_block.md',
}

_BLOCK_BEGIN = '<!-- BEGIN lager-cli agent guide v{version} sha256={digest} -->'
_BLOCK_END = '<!-- END lager-cli agent guide -->'
_BLOCK_RE = re.compile(
    r'<!-- BEGIN lager-cli agent guide v(?P<version>\S+) sha256=(?P<digest>[0-9a-f]{64}) -->\n'
    r'(?P<body>.*?)'
    r'<!-- END lager-cli agent guide -->\n?',
    re.S)
_RULE_MARK = '<!-- lager-cli agent rule v{version} sha256={digest} -->'
_RULE_MARK_RE = re.compile(
    r'<!-- lager-cli agent rule v(?P<version>\S+) sha256=(?P<digest>[0-9a-f]{64}) -->\n')


class AgentInstallError(Exception):
    """A target that cannot be installed as asked (unknown scope, not ours)."""


@dataclass
class Action:
    path: str
    action: str          # wrote | unchanged | updated | skipped (modified) | removed | kept (modified) | refused
    detail: str = ''

    def as_dict(self):
        out = {'path': self.path, 'action': self.action}
        if self.detail:
            out['detail'] = self.detail
        return out


@dataclass
class Report:
    actions: list = field(default_factory=list)

    def add(self, path, action, detail=''):
        self.actions.append(Action(str(path), action, detail))

    @property
    def blocked(self):
        """True when something was left alone that ``--force`` would change."""
        return any(a.action in ('skipped (modified)', 'kept (modified)', 'refused')
                   for a in self.actions)


# --------------------------------------------------------------------------
# Bundled content
# --------------------------------------------------------------------------

def bundled(rel):
    """The text of a file bundled under ``cli/agent/``."""
    return resources.files('cli.agent').joinpath(rel).read_text(encoding='utf-8')


def guide_text(topic):
    """The text `lager agent guide --topic TOPIC` prints."""
    if topic not in TOPICS:
        raise KeyError(topic)
    text = bundled(TOPICS[topic])
    return _strip_frontmatter(text) if topic == 'skill' else text


def _strip_frontmatter(text):
    if text.startswith('---\n'):
        end = text.find('\n---\n', 4)
        if end != -1:
            return text[end + 5:].lstrip('\n')
    return text


def _frontmatter_description(text):
    match = re.search(r'^description:\s*(.+)$', text, re.M)
    return match.group(1).strip() if match else 'Use the lager CLI.'


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _version():
    from .. import __version__
    return __version__


# --------------------------------------------------------------------------
# Locations
# --------------------------------------------------------------------------

def project_root(start=None):
    """The nearest directory at or above ``start`` holding ``.git``, else ``start``.

    ``.git`` is a directory in a clone and a file in a worktree; either marks
    the root. Only the filesystem is read.
    """
    start = Path(start or os.getcwd()).resolve()
    for candidate in (start, *start.parents):
        if (candidate / '.git').exists():
            return candidate
    return start


def target_path(target, scope, root=None, home=None):
    """Where ``target`` installs for ``scope``. Raises for an unsupported pair."""
    if target not in TARGETS:
        raise AgentInstallError(f'unknown target: {target}')
    if scope not in SCOPES:
        raise AgentInstallError(f'unknown scope: {scope}')
    home = Path(home or Path.home())
    root = Path(root) if root else project_root()
    if target == 'claude':
        base = home if scope == 'user' else root
        return base / '.claude' / 'skills' / 'lager'
    if target == 'codex':
        return (home / '.codex' / 'AGENTS.md') if scope == 'user' else (root / 'AGENTS.md')
    if scope == 'user':
        raise AgentInstallError(
            'Cursor keeps user rules in its settings, not in a file. '
            'Install for a project with --scope project.')
    return root / '.cursor' / 'rules' / 'lager.mdc'


def expand_targets(target, scope):
    """``all`` becomes every target that supports ``scope``."""
    if target != 'all':
        return [target]
    return [t for t in TARGETS if not (t == 'cursor' and scope == 'user')]


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def _write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.lager-tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)


def _read_manifest(skill_dir):
    try:
        return json.loads((skill_dir / MANIFEST).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def install_skill(skill_dir, report, *, force=False):
    skill_dir = Path(skill_dir)
    manifest = _read_manifest(skill_dir)
    if manifest is None and skill_dir.exists() and any(skill_dir.iterdir()) and not force:
        report.add(skill_dir, 'refused',
                   'exists and was not installed by lager; use --force to replace it')
        return
    recorded = (manifest or {}).get('files', {})
    written = {}
    for rel in SKILL_FILES:
        text = bundled(f'skill/lager/{rel}')
        path = skill_dir / rel
        if path.exists():
            current = path.read_text(encoding='utf-8')
            if _sha(current) == _sha(text):
                report.add(path, 'unchanged')
                written[rel] = _sha(text)
                continue
            if not force and recorded.get(rel) != _sha(current):
                report.add(path, 'skipped (modified)', 'edited since lager wrote it; use --force')
                written[rel] = recorded.get(rel, _sha(current))
                continue
            _write_atomic(path, text)
            report.add(path, 'updated')
        else:
            _write_atomic(path, text)
            report.add(path, 'wrote')
        written[rel] = _sha(text)
    _write_atomic(skill_dir / MANIFEST, json.dumps(
        {'cli_version': _version(), 'files': written}, indent=2, sort_keys=True) + '\n')


def uninstall_skill(skill_dir, report, *, force=False):
    skill_dir = Path(skill_dir)
    manifest = _read_manifest(skill_dir)
    if manifest is None:
        if skill_dir.exists():
            report.add(skill_dir, 'refused', 'not installed by lager; left alone')
        return
    kept = False
    for rel, digest in sorted(manifest.get('files', {}).items()):
        path = skill_dir / rel
        if not path.exists():
            continue
        if _sha(path.read_text(encoding='utf-8')) != digest and not force:
            report.add(path, 'kept (modified)', 'edited since lager wrote it; use --force')
            kept = True
            continue
        path.unlink()
        report.add(path, 'removed')
    if not kept:
        (skill_dir / MANIFEST).unlink(missing_ok=True)
        for sub in sorted({p.parent for p in skill_dir.rglob('*')} | {skill_dir},
                          key=lambda p: len(p.parts), reverse=True):
            try:
                sub.rmdir()
            except OSError:
                pass


def _block(text):
    body = text if text.endswith('\n') else text + '\n'
    return (_BLOCK_BEGIN.format(version=_version(), digest=_sha(body)) + '\n'
            + body + _BLOCK_END + '\n')


def install_block(path, report, *, force=False):
    path = Path(path)
    new = _block(bundled('templates/agents_block.md'))
    current = path.read_text(encoding='utf-8') if path.exists() else ''
    match = _BLOCK_RE.search(current)
    if match is None:
        sep = '' if not current or current.endswith('\n\n') else ('\n' if current.endswith('\n') else '\n\n')
        _write_atomic(path, current + sep + new)
        report.add(path, 'wrote')
        return
    if match.group(0).rstrip('\n') == new.rstrip('\n'):
        report.add(path, 'unchanged')
        return
    if _sha(match.group('body')) != match.group('digest') and not force:
        report.add(path, 'skipped (modified)', 'the lager block was edited; use --force')
        return
    _write_atomic(path, current[:match.start()] + new + current[match.end():])
    report.add(path, 'updated')


def uninstall_block(path, report, *, force=False):
    path = Path(path)
    if not path.exists():
        return
    current = path.read_text(encoding='utf-8')
    match = _BLOCK_RE.search(current)
    if match is None:
        return
    if _sha(match.group('body')) != match.group('digest') and not force:
        report.add(path, 'kept (modified)', 'the lager block was edited; use --force')
        return
    before = current[:match.start()].rstrip('\n')
    after = current[match.end():].lstrip('\n')
    # Rejoin with one blank line, taking back the separator install added.
    rest = '\n\n'.join(part for part in (before, after.rstrip('\n')) if part)
    if rest.strip():
        _write_atomic(path, rest + '\n')
        report.add(path, 'removed', 'lager block only')
    else:
        path.unlink()
        report.add(path, 'removed')


def _cursor_rule():
    skill = bundled('skill/lager/SKILL.md')
    body = _strip_frontmatter(skill)
    mark = _RULE_MARK.format(version=_version(), digest=_sha(body))
    front = ('---\n'
             f'description: {_frontmatter_description(skill)}\n'
             'alwaysApply: false\n'
             '---\n')
    return front + mark + '\n' + body


def _rule_body(text):
    """``(digest, body)`` of an installed Cursor rule, or ``None`` if not ours."""
    match = _RULE_MARK_RE.search(text)
    if match is None:
        return None
    return match.group('digest'), text[match.end():]


def install_rule(path, report, *, force=False):
    path = Path(path)
    new = _cursor_rule()
    if path.exists():
        current = path.read_text(encoding='utf-8')
        if current == new:
            report.add(path, 'unchanged')
            return
        ours = _rule_body(current)
        if ours is None and not force:
            report.add(path, 'refused', 'exists and was not installed by lager; use --force')
            return
        if ours is not None and _sha(ours[1]) != ours[0] and not force:
            report.add(path, 'skipped (modified)', 'edited since lager wrote it; use --force')
            return
        _write_atomic(path, new)
        report.add(path, 'updated')
        return
    _write_atomic(path, new)
    report.add(path, 'wrote')


def uninstall_rule(path, report, *, force=False):
    path = Path(path)
    if not path.exists():
        return
    ours = _rule_body(path.read_text(encoding='utf-8'))
    if ours is None:
        report.add(path, 'refused', 'not installed by lager; left alone')
        return
    if _sha(ours[1]) != ours[0] and not force:
        report.add(path, 'kept (modified)', 'edited since lager wrote it; use --force')
        return
    path.unlink()
    report.add(path, 'removed')


def claude_md_path(skill_dir):
    """The CLAUDE.md beside a skill directory: ``<base>/.claude/CLAUDE.md``.

    Claude Code reads it at the start of every session, in a project
    (``.claude/CLAUDE.md``) and for the user (``~/.claude/CLAUDE.md``). It
    loads a skill only when the model chooses to, so the short rules go here
    too, in the same managed block as AGENTS.md.
    """
    return Path(skill_dir).parent.parent / 'CLAUDE.md'


def install_claude(skill_dir, report, *, force=False):
    install_skill(skill_dir, report, force=force)
    install_block(claude_md_path(skill_dir), report, force=force)


def uninstall_claude(skill_dir, report, *, force=False):
    uninstall_skill(skill_dir, report, force=force)
    uninstall_block(claude_md_path(skill_dir), report, force=force)


_INSTALL = {'claude': install_claude, 'codex': install_block, 'cursor': install_rule}
_UNINSTALL = {'claude': uninstall_claude, 'codex': uninstall_block, 'cursor': uninstall_rule}


def install(target, scope, *, force=False, root=None, home=None):
    report = Report()
    for name in expand_targets(target, scope):
        _INSTALL[name](target_path(name, scope, root, home), report, force=force)
    return report


def uninstall(target, scope, *, force=False, root=None, home=None):
    report = Report()
    for name in expand_targets(target, scope):
        _UNINSTALL[name](target_path(name, scope, root, home), report, force=force)
    return report


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------

def status(*, root=None, home=None):
    """One entry per target and scope: installed, its version, current, modified."""
    entries = []
    for scope in SCOPES:
        for name in TARGETS:
            try:
                path = target_path(name, scope, root, home)
            except AgentInstallError:
                continue
            entry = {'target': name, 'scope': scope, 'path': str(path),
                     'installed': False, 'version': None, 'current': False,
                     'modified': []}
            if name == 'claude':
                manifest = _read_manifest(path)
                if manifest is not None:
                    entry['installed'] = True
                    entry['version'] = manifest.get('cli_version')
                    files = manifest.get('files', {})
                    entry['modified'] = sorted(
                        rel for rel, digest in files.items()
                        if (path / rel).exists()
                        and _sha((path / rel).read_text(encoding='utf-8')) != digest)
                    # Current: every file the user has not edited matches
                    # this CLI. An edited file is reported in `modified`.
                    entry['current'] = all(
                        (path / rel).exists()
                        and (path / rel).read_text(encoding='utf-8') == bundled(f'skill/lager/{rel}')
                        for rel in SKILL_FILES if rel not in entry['modified'])
            elif name == 'codex' and path.exists():
                match = _BLOCK_RE.search(path.read_text(encoding='utf-8'))
                if match:
                    entry['installed'] = True
                    entry['version'] = match.group('version')
                    if _sha(match.group('body')) != match.group('digest'):
                        entry['modified'] = ['lager block']
                    entry['current'] = match.group(0).rstrip('\n') == \
                        _block(bundled('templates/agents_block.md')).rstrip('\n')
            elif name == 'cursor' and path.exists():
                text = path.read_text(encoding='utf-8')
                ours = _rule_body(text)
                if ours:
                    entry['installed'] = True
                    entry['version'] = _RULE_MARK_RE.search(text).group('version')
                    if _sha(ours[1]) != ours[0]:
                        entry['modified'] = ['rule']
                    entry['current'] = text == _cursor_rule()
            entries.append(entry)
    return entries
