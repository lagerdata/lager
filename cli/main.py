# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.cli

    Command line interface entry point
"""
import warnings
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import trio
    import trio_websocket

import os
import urllib.parse
import sys

import click

from . import __version__
from .config import read_config_file
from .context import LagerContext
from .core.group_usage import CommandFirstUsageMixin
from .update_check import start_background_check, notify_if_update_available


def _launch_terminal():
    """Launch the interactive Lager Terminal."""
    try:
        from .terminal.ui.repl import LagerREPL
        repl = LagerREPL()
        repl.run()
    except ImportError as e:
        click.echo(f"Lager Terminal dependencies not installed: {e}")
        click.echo("Install with: pip install prompt_toolkit rich")
        click.echo("\nShowing help instead:\n")
        return False
    return True


@click.command('terminal')
def terminal_cmd():
    """Launch the interactive Lager Terminal"""
    if not _launch_terminal():
        raise SystemExit(1)

# Communication commands (from cli.commands.communication)
from .commands.communication import uart, console, ble, ble_sniffer, blufi, _wifi, usb, spi, i2c, router

# Development commands (from cli.commands.development)
from .commands.development import _debug, arm, python, devenv
from .commands.development.runs import runs

# Power commands (from commands/power/)
from .commands.power.supply import supply
from .commands.power.battery import battery
from .commands.power.solar import solar
from .commands.power.eload import eload

# Measurement commands (from commands/measurement/)
from .commands.measurement.adc import adc
from .commands.measurement.dac import dac
from .commands.measurement.gpi import gpi
from .commands.measurement.gpo import gpo
from .commands.measurement.scope import scope
from .commands.measurement.logic import logic
from .commands.measurement.thermocouple import thermocouple
from .commands.measurement.dmm import dmm
from .commands.measurement.audio import audio
from .commands.measurement.watt import watt
from .commands.measurement.energy import energy

# Security commands (from commands/security/)
from .commands.security.hsm import hsm

# Box commands (from commands.box package)
from .commands.box import hello, boxes, instruments, nets, ssh, box
from .commands.box.config import box_config
from .commands.box.dut import box_dut
from .commands.box.bench import box_bench
from .commands.box.ssh_setup import ssh_setup, authorize
from .commands.box.diagnose import diagnose
from .commands.box.drivers import drivers
from .commands.box.policy import policy
from .commands.custom import custom

# Utility commands (from commands.utility package)
from .commands.utility import defaults, binaries, update, exec_, logs, webcam, install, uninstall, install_wheel, login, logout, whoami, lease, agent

def _check_venv_shadowing():
    """Warn if a system-installed lager is shadowing the venv version."""
    virtual_env = os.environ.get('VIRTUAL_ENV')
    if not virtual_env:
        return

    # If VIRTUAL_ENV is set but sys.prefix doesn't point to it, the
    # system `lager` entry-point script (with a hardcoded shebang) is
    # running instead of the venv's copy.  This is the exact shadowing
    # scenario we want to catch.
    if os.path.realpath(sys.prefix) == os.path.realpath(virtual_env):
        return

    click.secho(
        f"WARNING: Lager CLI v{__version__} runs from a system Python ({sys.prefix}), "
        f"not from your active virtual environment ({virtual_env}).",
        fg='yellow', err=True,
    )
    click.secho(
        "This can cause version mismatches. To fix:\n"
        "  hash -r              # clear shell cache, then retry\n"
        "  pip install --force-reinstall lager-cli   # if hash -r alone doesn't help\n"
        "Or uninstall the system version:\n"
        "  deactivate && pip uninstall lager-cli && source <venv>/bin/activate",
        fg='yellow', err=True,
    )
    click.echo(err=True)


def _decode_environment():
    for key in os.environ:
        if key.startswith('LAGER_'):
            os.environ[key] = urllib.parse.unquote(os.environ[key])


class _agent_error_translation:
    """Report Click failures in a form scripts and agents can use.

    * A usage error (bad option, missing argument) in JSON output mode
      becomes the JSON error envelope, still exiting 2. Text mode keeps
      Click's own usage message.
    * Any other ``click.ClickException`` a command raises becomes the
      envelope too, in JSON mode or under the command's own ``--json``,
      with the same exit code.
    * ``click.Abort`` from a prompt that hit end-of-input, with no terminal
      on stdin, exits ``CONFIRMATION_REQUIRED`` (8) with a hint to
      re-run with ``--yes``, instead of a bare "Aborted!" and exit 1 that
      cannot be told apart from any other failure.
    """

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        from .errors import LagerError
        from .output import (resolve_mode, errors_as_json, stdin_is_tty,
                             confirmation_required_error)
        from . import exit_codes

        if exc is None:
            return False
        if isinstance(exc, click.UsageError) and resolve_mode() == 'json':
            fixes = []
            if exc.ctx is not None:
                fixes.append(f'See the usage: {exc.ctx.command_path} --help')
            raise LagerError(
                exc.format_message(), fixes=fixes,
                exit_code=exc.exit_code, code=exit_codes.name_for(exit_codes.USAGE),
            ) from exc
        if (isinstance(exc, click.ClickException) and not isinstance(exc, LagerError)
                and errors_as_json()):
            # A command's own ClickException: the envelope, not "Error: ...".
            raise LagerError(exc.format_message(), exit_code=exc.exit_code) from exc
        if isinstance(exc, click.Abort) and _abort_was_end_of_input(exc) \
                and not stdin_is_tty():
            raise confirmation_required_error() from exc
        if isinstance(exc, click.Abort) and errors_as_json():
            # Click would print a bare "Aborted!" line.
            raise LagerError('Aborted.') from exc
        return False


def _abort_was_end_of_input(exc):
    """True when ``click.Abort`` came from a prompt that read end-of-input.

    Click's prompts raise ``Abort() from None`` on EOFError: the cause is
    hidden but the EOFError stays as ``__context__``. A command's own
    ``raise click.Abort()`` after a validation message has no such context,
    and keeps its plain "Aborted!" and exit 1.
    """
    return isinstance(exc.__context__, EOFError)


class SectionedGroup(CommandFirstUsageMixin, click.Group):
    """Root CLI group that lists commands under category headings.

    A flat, alphabetical wall of 40+ commands is hard for a new user to scan.
    This renders ``lager --help`` with the commands grouped into the same
    categories the codebase already organises them by (see imports above), so
    a newcomer can find "the power-supply one" or "the debug one" at a glance.

    Any command not listed in ``COMMAND_SECTIONS`` (e.g. a newly added one that
    nobody categorised yet) still shows up — under a trailing "Other" section —
    so commands can never silently disappear from help.
    """

    COMMAND_SECTIONS = [
        ("Debug & development", ["debug", "python", "runs", "arm", "devenv", "exec",
                                 "lease"]),
        ("Power", ["supply", "battery", "solar", "eload"]),
        ("Measurement & I/O", ["scope", "logic", "energy", "adc", "dac",
                                "gpi", "gpo", "thermocouple", "dmm", "audio", "watt"]),
        ("Communication", ["uart", "console", "usb", "spi", "i2c", "ble", "ble-sniffer",
                            "blufi", "router"]),
        ("Security", ["hsm"]),
        ("Box setup & management", ["hello", "boxes", "box-config", "dut", "policy",
                                    "nets", "instruments", "drivers", "custom",
                                    "ssh", "ssh-setup", "defaults", "webcam"]),
        ("Install & maintenance", ["update", "install", "uninstall",
                                   "install-wheel", "binaries", "logs",
                                   "terminal", "agent"]),
    ]

    def make_context(self, info_name, args, parent=None, **extra):
        # Root option parsing (`lager --bogus`) fails here, before invoke.
        with _agent_error_translation():
            return super().make_context(info_name, args, parent=parent, **extra)

    def invoke(self, ctx):
        # Subcommand parsing and every command body run inside here.
        from .output import guard_prompts, json_stderr_backstop, note_json_flag
        from .agent.read_only import enforce_read_only
        from .agent.policy import map_policy_refusals
        from .agent.safety import safety_in_help
        with json_stderr_backstop(), _agent_error_translation(), guard_prompts(), \
                note_json_flag(), enforce_read_only(), safety_in_help(), \
                map_policy_refusals():
            return super().invoke(ctx)

    def resolve_command(self, ctx, args):
        """Resolve built-in commands as usual; fall back to custom drivers.

        A name no built-in command answers to may be a custom driver installed
        on the target box (`lager <type> <NET> <action>`). Only then does the
        CLI ask the box (cached for five minutes); help and completion never
        reach this path, and built-in names can never be shadowed.
        """
        name = args[0] if args else None
        if (name and not ctx.resilient_parsing and not name.startswith('-')
                and self.get_command(ctx, name) is None):
            from .core.custom_drivers import custom_driver_command
            cmd = custom_driver_command(name, list(args[1:]))
            if cmd is not None:
                return name, cmd, args[1:]
        return super().resolve_command(ctx, args)

    def format_commands(self, ctx, formatter):
        # Collect visible commands keyed by name.
        commands = {}
        for name in self.list_commands(ctx):
            cmd = self.get_command(ctx, name)
            if cmd is None or getattr(cmd, "hidden", False):
                continue
            commands[name] = cmd

        if not commands:
            return

        # One shared column width so every section's short-help lines up.
        col_max = max(len(name) for name in commands)
        limit = formatter.width - 6 - col_max

        assigned = set()
        sections = []
        for title, names in self.COMMAND_SECTIONS:
            rows = []
            for name in names:
                cmd = commands.get(name)
                if cmd is None:
                    continue
                assigned.add(name)
                rows.append((name, cmd.get_short_help_str(limit)))
            if rows:
                sections.append((title, rows))

        leftovers = sorted(
            (name, commands[name].get_short_help_str(limit))
            for name in commands if name not in assigned
        )
        if leftovers:
            sections.append(("Other", leftovers))

        for title, rows in sections:
            with formatter.section(title):
                formatter.write_dl(rows, col_max=col_max)


@click.group(cls=SectionedGroup, invoke_without_command=True)
@click.pass_context
@click.option('--version', 'see_version', is_flag=True, help='See package version')
@click.option('--debug', 'debug', is_flag=True, help='Show debug output', default=False)
@click.option('--colorize', 'colorize', is_flag=True, help='Enable colored terminal output', default=False)
@click.option('--output', 'output_mode', type=click.Choice(['text', 'json']), default=None,
              help='Output format. json: results as one JSON object on stdout, '
                   'errors as one JSON object on stderr. Default: $LAGER_OUTPUT, else text.')
@click.option('--interpreter', '-i', required=False, default=None, help='Select a specific interpreter / user interface', hidden=True)
def cli(ctx=None, see_version=None, debug=False, colorize=False, output_mode=None, interpreter=None):
    """
        Lager CLI
    """
    _check_venv_shadowing()

    if os.getenv('LAGER_DECODE_ENV'):
        _decode_environment()

    # Each invocation starts from the flag/env; a JSON mode set by an earlier
    # in-process invocation (the REPL, tests) must not leak into this one.
    from .output import reset_mode, set_mode
    reset_mode()
    if output_mode:
        set_mode(output_mode)

    if see_version:
        from .output import emit
        emit({'version': __version__}, lambda data: click.echo(data['version']))
        click.get_current_context().exit(0)
    if ctx.invoked_subcommand is None:
        # Launch the interactive terminal only for a human at a terminal. A
        # script or agent (no TTY) would hang in the REPL; give it help.
        from .output import stdin_is_tty, stdout_is_tty
        if not (stdin_is_tty() and stdout_is_tty()) or not _launch_terminal():
            click.echo(ctx.get_help())
    else:
        setup_context(ctx, debug, colorize, interpreter)
        _schedule_update_check(ctx)

cli.add_command(adc)
cli.add_command(ble)
cli.add_command(ble_sniffer)
cli.add_command(blufi)
cli.add_command(_debug)
cli.add_command(defaults)
cli.add_command(devenv)
cli.add_command(exec_)
cli.add_command(uart)
cli.add_command(console)
cli.add_command(python)
cli.add_command(runs)
cli.add_command(_wifi)
cli.add_command(webcam)
cli.add_command(scope)
cli.add_command(logic)
cli.add_command(supply)
cli.add_command(battery)
cli.add_command(eload)
cli.add_command(nets)
cli.add_command(drivers)
cli.add_command(custom)
cli.add_command(solar)
cli.add_command(usb)
cli.add_command(spi)
cli.add_command(i2c)
cli.add_command(router)
cli.add_command(hello)
cli.add_command(policy)
cli.add_command(diagnose)
cli.add_command(arm)
cli.add_command(thermocouple)
cli.add_command(dmm)
cli.add_command(audio)
cli.add_command(watt)
cli.add_command(energy)
cli.add_command(hsm)
cli.add_command(dac)
cli.add_command(gpi)
cli.add_command(gpo)
cli.add_command(boxes)
# `lager box` is a hidden, deprecated alias group: its former subcommands
# now live at top level as `lager box-config` and `lager dut`.
cli.add_command(box)
cli.add_command(box_config)
cli.add_command(box_dut)
cli.add_command(box_bench)
cli.add_command(instruments)
cli.add_command(ssh)
cli.add_command(ssh_setup)
# Hidden, deprecated alias for `lager ssh-setup`.
cli.add_command(authorize)
# `lager update` is the canonical box-update command. It previously also
# existed as `lager box update`; that form was removed in favor of the
# shorter top-level spelling.
cli.add_command(update)
cli.add_command(logs)
cli.add_command(binaries)
cli.add_command(install)
cli.add_command(uninstall)
cli.add_command(install_wheel)
cli.add_command(login)
cli.add_command(logout)
cli.add_command(whoami)
cli.add_command(lease)
cli.add_command(terminal_cmd)
cli.add_command(agent)

def _schedule_update_check(ctx):
    """Start a background update check and register a close callback to show the result."""
    # Skip in CI, when explicitly disabled, and in JSON output mode, where
    # the notice would land in output a script or agent parses.
    from .output import resolve_mode
    if os.getenv('CI') or os.getenv('LAGER_NO_UPDATE_CHECK') or resolve_mode() == 'json':
        return
    thread, result_holder = start_background_check()
    ctx.call_on_close(lambda: notify_if_update_available(__version__, thread, result_holder))


def setup_context(ctx, debug, colorize, interpreter):
    """
        Setup the CLI context
    """
    config = read_config_file()
    ctx.obj = LagerContext(
        ctx=ctx,
        defaults=config['LAGER'],
        debug=debug,
        style=click.style if colorize else lambda string, **kwargs: string,
        interpreter=interpreter,
    )


def main():
    """Console script entry point: run the Click CLI behind a friendly
    top-level error funnel.

    Click already renders usage errors and ``LagerError`` nicely on its own.
    This wrapper is the safety net for everything else — a box connection
    that drops deep inside a request, a known USB/instrument errno, or a
    genuinely unexpected exception. Instead of a raw Python traceback, the
    user gets a "problem + how to fix" message. The full traceback is never
    lost: ``--debug`` (or ``LAGER_DEBUG=1``) re-raises it verbatim.
    """
    try:
        cli()
    except SystemExit:
        # Normal exit path (incl. ctx.exit / Click's handling of
        # LagerError and usage errors). Pass it straight through.
        raise
    except KeyboardInterrupt:
        click.secho('Aborted.', fg='red', err=True)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - last-resort user-facing handler
        from .errors import (
            connection_error, system_error, render_error,
            is_connection_error, _debug_enabled,
        )

        # A LagerError (or other Click error) that escaped Click's own
        # handling, e.g. raised outside command invocation. Render it
        # with its own styled output rather than the generic fallback.
        if isinstance(exc, click.ClickException):
            exc.show()
            sys.exit(exc.exit_code)

        # A connection/timeout that no closer handler caught.
        if is_connection_error(exc):
            err = connection_error(exc)
            err.show()
            sys.exit(err.exit_code)

        # A known instrument/USB errno (EBUSY / ENODEV / ETIMEDOUT).
        mapped = system_error(exc)
        if mapped is not None:
            mapped.show()
            sys.exit(mapped.exit_code)

        # Truly unexpected. Show the real traceback if the user asked for it;
        # otherwise summarize and point them at --debug.
        if _debug_enabled():
            raise
        click.echo(render_error(
            'Something went wrong.',
            cause=f'{type(exc).__name__}: {exc}',
            fixes=[
                'Re-run as `lager --debug <command>` (or set LAGER_DEBUG=1) to see the full traceback.',
                'If this keeps happening, share that output with Lager support.',
            ],
        ), err=True)
        sys.exit(1)


if __name__ == '__main__':
    main()
