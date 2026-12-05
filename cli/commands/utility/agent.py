# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.commands.utility.agent

    `lager agent`: give an AI coding agent the guide to this CLI.
"""
import os

import click

from ... import exit_codes
from ...agent import install as agent_install
from ...output import emit, json_flag_default, wants_json

_TARGET = click.Choice(['claude', 'codex', 'cursor', 'all'])
_SCOPE = click.Choice(['project', 'user'])


def _shown(path):
    """A path relative to the current directory when it is under it."""
    try:
        rel = os.path.relpath(path)
    except ValueError:
        return path
    return path if rel.startswith('..') else rel


def _finish(report, as_json, verb):
    if wants_json(as_json):
        emit({'actions': [a.as_dict() for a in report.actions],
              'blocked': report.blocked})
    else:
        if not report.actions:
            click.echo(f'Nothing to {verb}.')
        for a in report.actions:
            line = f'{a.action}: {_shown(a.path)}'
            if a.detail:
                line += f' ({a.detail})'
            color = 'yellow' if a.action in ('skipped (modified)', 'kept (modified)', 'refused') else None
            click.secho(line, fg=color)
    if report.blocked:
        raise click.exceptions.Exit(exit_codes.FAILURE)


def _run(fn, target, scope, force):
    from ...errors import LagerError
    try:
        return fn(target, scope, force=force)
    except agent_install.AgentInstallError as e:
        raise LagerError(str(e), exit_code=exit_codes.NOT_SUPPORTED) from None


@click.group(name='agent')
def agent():
    """Set up AI coding agents (Claude Code, Codex, Cursor) to use lager.

    The guide is bundled with this CLI, so it always matches the installed
    version. Run `lager agent install` again after `pip install -U lager-cli`.
    """


@agent.command('install')
@click.option('--target', type=_TARGET, default='claude', show_default=True,
              help='Which agent: claude (skill), codex (AGENTS.md), cursor (rule), or all.')
@click.option('--scope', type=_SCOPE, default='project', show_default=True,
              help='project: this repository (the git root, else this directory). user: your home directory.')
@click.option('--force', is_flag=True, default=False,
              help='Replace files you edited, and files lager did not write.')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print what was done as one JSON object.')
def install_cmd(target, scope, force, as_json):
    """Install or update the lager guide for an AI agent.

    Writes nothing outside the guide's own files. A file you edited is kept
    (exit 1) unless you pass --force. Safe to run again.
    """
    _finish(_run(agent_install.install, target, scope, force), as_json, 'install')


@agent.command('uninstall')
@click.option('--target', type=_TARGET, default='claude', show_default=True,
              help='Which agent: claude, codex, cursor, or all.')
@click.option('--scope', type=_SCOPE, default='project', show_default=True,
              help='project or user, as for install.')
@click.option('--force', is_flag=True, default=False,
              help='Also remove files you edited.')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print what was done as one JSON object.')
def uninstall_cmd(target, scope, force, as_json):
    """Remove the lager guide that `lager agent install` wrote.

    Removes only what lager wrote: an edited file is kept (exit 1) unless you
    pass --force, and text around the lager block in AGENTS.md stays.
    """
    _finish(_run(agent_install.uninstall, target, scope, force), as_json, 'remove')


@agent.command('status')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the status as one JSON object.')
def status_cmd(as_json):
    """Show where the lager guide is installed, and whether it is current."""
    from ... import __version__
    entries = agent_install.status()
    if wants_json(as_json):
        emit({'cli_version': __version__, 'installs': entries})
        return
    click.echo(f'lager CLI {__version__}')
    installed = [e for e in entries if e['installed']]
    if not installed:
        click.echo('The agent guide is not installed. Run: lager agent install')
        return
    for e in installed:
        state = 'current' if e['current'] else 'out of date: run lager agent install'
        if e['modified']:
            state += f"; edited: {', '.join(e['modified'])}"
        click.echo(f"{e['target']:<7} {e['scope']:<8} v{e['version']}  {state}  {_shown(e['path'])}")


@agent.command('guide')
@click.option('--topic', type=click.Choice(sorted(agent_install.TOPICS)), default='skill',
              show_default=True, help='Which part of the guide to print.')
@click.option('--list', 'list_topics', is_flag=True, default=False,
              help='List the topics.')
def guide_cmd(topic, list_topics):
    """Print the lager guide for AI agents, for any agent to read.

    skill: how to use lager safely. commands: every command, its options and
    its safety class. python-api: the API for `lager python` scripts.
    troubleshooting: what to do for each failure. agents: the short block
    `install --target codex` puts in AGENTS.md.
    """
    from ...output import emit
    if list_topics:
        topics = sorted(agent_install.TOPICS)
        emit({"topics": topics}, lambda _: [click.echo(name) for name in topics])
        return
    # The guide is a document, printed as text even in JSON mode: the skill
    # tells agents to set LAGER_OUTPUT=json, and an agent reads or greps the
    # guide; one JSON string of the whole document is neither.
    click.echo(agent_install.guide_text(topic), nl=False)
