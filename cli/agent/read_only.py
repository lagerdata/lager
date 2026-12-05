# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.agent.read_only

    ``LAGER_READ_ONLY=1``: lager runs only the commands that read.

    The skill asks an agent to get a human's approval before it changes the
    bench. This makes the CLI enforce it: with the variable set, every
    command that is not classed ``read`` in :mod:`cli.agent.safety` exits
    with code 10 (``read_only``) before it does anything. That includes
    ``lager python`` (a script can do anything), the interactive commands,
    and any command the table does not know, such as a custom driver.

    Help (``--help``) and ``--version`` still work: Click handles them while
    parsing, before any command runs.
"""

import os

import click

from .. import exit_codes

ENV = 'LAGER_READ_ONLY'


def read_only_enabled():
    from ..output import _truthy
    return _truthy(os.environ.get(ENV))


def command_path(ctx):
    """The command path without the root: ``'supply voltage'``."""
    names = []
    while ctx is not None and ctx.parent is not None:
        names.append(ctx.command.name)
        ctx = ctx.parent
    return ' '.join(reversed(names))


def read_only_error(path, cls):
    from ..errors import LagerError
    what = {
        'actuate': 'it can change an instrument or the DUT',
        'admin': 'it can change the box or the local configuration',
        'interactive': 'it needs a human at a terminal',
    }.get(cls, 'lager does not know whether it only reads')
    return LagerError(
        f"Not allowed while {ENV} is set: lager {path}",
        cause=f'{ENV} allows only commands that read, and {what}.',
        # One fix only. This error is what an agent sees, and it must not
        # read a way around the setting as a next step: turning read-only
        # mode off is the human's decision (see overview.mdx, Read-only mode).
        fixes=[
            'Ask a human to run this command in their own shell, where LAGER_READ_ONLY is not set.',
        ],
        exit_code=exit_codes.READ_ONLY,
    )


def check(ctx):
    """Refuse the command ``ctx`` is about to run unless it only reads."""
    if isinstance(ctx.command, click.Group) and ctx.invoked_subcommand:
        return  # The subcommand is checked when it runs.
    from .safety import ACTUATES_WITH, READ, _given, classify_call
    path = command_path(ctx)
    if not path:
        return
    cls = classify_call(path, ctx.params)
    if cls != READ:
        shown = path
        for name in ACTUATES_WITH.get(path, ()):
            if _given(ctx.params.get(name)):
                shown += ' --' + name.replace('_', '-')
        raise read_only_error(shown, cls)


class enforce_read_only:
    """While active, check each command against ``LAGER_READ_ONLY``.

    Wraps :meth:`click.Command.invoke`, which runs every command's callback,
    the way :class:`cli.output.guard_prompts` wraps the prompts. Does nothing
    when the variable is not set.
    """

    def __enter__(self):
        self._saved = None
        if not read_only_enabled():
            return self
        self._saved = click.Command.invoke
        real_invoke = self._saved

        def checked_invoke(command, ctx):
            check(ctx)
            return real_invoke(command, ctx)

        click.Command.invoke = checked_invoke
        return self

    def __exit__(self, *exc):
        if self._saved is not None:
            click.Command.invoke = self._saved
        return False
