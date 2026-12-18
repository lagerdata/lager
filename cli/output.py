# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.output

    Output mode for the CLI: human text, or JSON for scripts and AI agents.

    The mode comes from, in order:

    1. the root option ``lager --output json <command>``,
    2. a command's own ``--json`` flag (which switches the whole invocation,
       so a failure after that point is reported as JSON too),
    3. the ``LAGER_OUTPUT`` environment variable (``text`` or ``json``),
    4. ``text``.

    In JSON mode, a command's result is one JSON object on stdout, and a
    failure is one JSON object on stderr -- the *error envelope*::

        {"error": {"code": "unreachable", "exit_code": 4,
                   "problem": "...", "cause": "...", "fixes": ["..."],
                   "lager_version": "0.64.0"}}

    ``code`` and ``exit_code`` come from :mod:`cli.exit_codes`. Text mode
    output is unchanged.
"""
import json
import os
import sys

import click

from . import exit_codes

MODES = ('text', 'json')

#: Set by the root ``--output`` option or a command's ``--json`` flag.
_mode_override = None


def set_mode(mode):
    """Fix the output mode for the rest of this process."""
    global _mode_override
    if mode not in MODES:
        raise ValueError(f'unknown output mode: {mode!r}')
    _mode_override = mode


def reset_mode():
    """Forget any mode set by :func:`set_mode` (used by tests)."""
    global _mode_override, _json_flag_given
    _mode_override = None
    _json_flag_given = False


#: True once a command ran with its own ``--json`` flag set (see
#: :class:`note_json_flag`).
_json_flag_given = False


def errors_as_json():
    """True when an error should be the JSON envelope, not styled text.

    That is JSON output mode, or a command run with its own ``--json`` flag:
    ``lager adc adc1 --json`` whose box call fails must not print prose to a
    caller that is parsing JSON. Unlike JSON mode, a local ``--json`` does not
    stop prompts (see :func:`prompts_allowed`).
    """
    return _json_flag_given or resolve_mode() == 'json'


class note_json_flag:
    """While active, note each command run with its own ``--json`` flag set.

    Wraps :meth:`click.Command.invoke`, which runs after a command's options
    are parsed and before its body, so an error the body raises is rendered
    as the envelope. Every ``--json`` option in the CLI is an output flag.
    """

    def __enter__(self):
        self._saved = click.Command.invoke
        real_invoke = self._saved

        def noting_invoke(self, ctx):
            global _json_flag_given
            for param in self.params:
                if (isinstance(param, click.Option) and '--json' in param.opts
                        and ctx.params.get(param.name) is True):
                    _json_flag_given = True
            return real_invoke(self, ctx)

        click.Command.invoke = noting_invoke
        return self

    def __exit__(self, *exc):
        click.Command.invoke = self._saved
        return False


def _argv_mode(argv):
    """The root ``--output`` value from argv, or ``None``.

    Read straight from argv so an error raised before Click has parsed the
    root options is still rendered in the mode the caller asked for. Only
    the options ahead of the first command name count: ``--output`` further
    right belongs to a subcommand (or to a script ``lager python`` runs).
    """
    for i, token in enumerate(argv):
        if token == '--output':
            return argv[i + 1] if i + 1 < len(argv) else None
        if token.startswith('--output='):
            return token.split('=', 1)[1]
        if not token.startswith('-'):
            return None
    return None


def resolve_mode():
    """The output mode in effect: ``'text'`` or ``'json'``."""
    if _mode_override:
        return _mode_override
    mode = _argv_mode(sys.argv[1:])
    if mode in MODES:
        return mode
    env = (os.environ.get('LAGER_OUTPUT') or '').strip().lower()
    if env in MODES:
        return env
    return 'text'


def wants_json(local=False):
    """True when this command should print JSON.

    ``local`` is the command's own ``--json`` flag. Passing it as true also
    switches the process to JSON mode, so a later error is an envelope.
    """
    if local:
        set_mode('json')
        return True
    return resolve_mode() == 'json'


def json_flag_default():
    """Default for a command's ``--json`` flag: on when JSON mode is selected.

    Click evaluates a subcommand's defaults after the root callback has read
    ``--output``, so ``lager --output json adc a1`` and ``LAGER_OUTPUT=json``
    reach every command's own JSON branch without a flag on each command.
    """
    return resolve_mode() == 'json'


def emit(data, human=None, *, local_json=False):
    """Print a command's result.

    In JSON mode, write ``data`` (a dict) as one compact JSON line on stdout.
    Otherwise call ``human(data)``, or pretty-print ``data`` if no ``human``
    renderer is given.
    """
    if wants_json(local_json):
        if not isinstance(data, dict):
            raise TypeError('JSON output must be a top-level object')
        click.echo(json.dumps(data, default=str))
    elif human is not None:
        human(data)
    else:
        click.echo(json.dumps(data, indent=2, default=str))


#: Plain stderr lines the JSON-mode backstop turned into JSON in this
#: process (see :class:`json_stderr_backstop`). The sweep test reads it, so a
#: command that keeps the contract only through the backstop stays visible.
backstop_lines = []


class _StderrBackstop:
    """A stand-in for ``sys.stderr`` that holds plain-text lines in JSON mode.

    JSON lines (an error envelope or a warning) pass through as they come.
    Any other line is held, and :class:`json_stderr_backstop` decides at the
    end what it becomes. Outside JSON mode every write passes through.
    """

    def __init__(self, real):
        self._real = real
        self._partial = ''
        self.held = []
        self.envelope_seen = False

    def write(self, text):
        if not errors_as_json():
            return self._real.write(text)
        self._partial += text
        while '\n' in self._partial:
            line, self._partial = self._partial.split('\n', 1)
            self._line(line)
        return len(text)

    def _line(self, line):
        import re
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and (obj.keys() & {'error', 'warning'}):
            if 'error' in obj:
                self.envelope_seen = True
            self._real.write(line + '\n')
            self._real.flush()
            return
        plain = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
        if plain:
            self.held.append(plain)

    def flush(self):
        self._real.flush()

    @property
    def buffer(self):
        backstop = self

        class _Buffer:
            def write(self, data):
                return backstop.write(bytes(data).decode('utf-8', errors='replace'))

            def flush(self):
                backstop.flush()
        return _Buffer()

    def __getattr__(self, name):
        return getattr(self._real, name)


def raw_stderr():
    """The real stderr, past the JSON-mode backstop.

    For output lager passes through as it comes, such as a script's output
    under ``lager python --json``: the backstop would hold each line until the
    command ends and wrap it in JSON.
    """
    err = sys.stderr
    return err._real if isinstance(err, _StderrBackstop) else err


class json_stderr_backstop:
    """In JSON mode, keep stderr to JSON lines for any command.

    Commands should print errors with ``die()`` and notes with :func:`warn`.
    For one that still writes plain text to stderr, this is the backstop:
    when the command fails and printed no error envelope, its plain lines
    become one envelope (the last line is the problem, the others the
    cause). Otherwise each plain line becomes a ``{"warning": ...}`` line.
    """

    def __enter__(self):
        import sys
        self._saved = sys.stderr
        self._proxy = _StderrBackstop(sys.stderr)
        sys.stderr = self._proxy
        return self

    def __exit__(self, exc_type, exc, tb):
        import sys
        proxy = self._proxy
        sys.stderr = self._saved
        if proxy._partial:
            proxy._line(proxy._partial)
            proxy._partial = ''
        if not proxy.held:
            return False
        backstop_lines.extend(proxy.held)
        failed = False
        if isinstance(exc, SystemExit):
            failed = exc.code not in (0, None)
        elif isinstance(exc, click.exceptions.Exit):
            failed = exc.exit_code != 0
        elif isinstance(exc, click.ClickException):
            # Rendered as the envelope by Click after this; the held lines
            # are what led up to it.
            proxy.envelope_seen = True
            failed = True
        if failed and not proxy.envelope_seen:
            code = exc.code if isinstance(exc, SystemExit) else getattr(exc, 'exit_code', 1)
            code = code if isinstance(code, int) and code in exit_codes.NAMES \
                else exit_codes.FAILURE
            problem = proxy.held[-1]
            if problem.startswith('Error: '):
                problem = problem[len('Error: '):]
            body = error_envelope(problem, exit_code=code,
                                  cause='\n'.join(proxy.held[:-1]) or None)
            self._saved.write(json.dumps(body, default=str) + '\n')
        else:
            for line in proxy.held:
                self._saved.write(json.dumps({'warning': {'message': line, 'fixes': []}})
                                  + '\n')
        self._saved.flush()
        return False


def _mark_json_flag(ctx, param, value):
    global _json_flag_given
    if value:
        _json_flag_given = True


def add_json_option(group):
    """Give every command under ``group`` a ``--json`` flag, where it has none.

    The flag does what a command's own ``--json`` does for errors (see
    :func:`errors_as_json`): it marks the run as JSON, and the helpers the
    command prints through (``post_net_command``, ``run_backend``) print one
    object. It does not switch the process mode. For groups whose commands
    all print through those helpers, such as ``scope`` and ``logic``.
    """
    def walk(cmd):
        if isinstance(cmd, click.Group):
            for sub in cmd.commands.values():
                walk(sub)
            return
        if any(isinstance(p, click.Option) and '--json' in p.opts for p in cmd.params):
            return
        cmd.params.append(click.Option(
            ['--json'], is_flag=True, expose_value=False, callback=_mark_json_flag,
            help='Emit a machine-readable JSON object instead of formatted text'))
    walk(group)


def echo_group_help(ctx):
    """What a group run without a subcommand prints: its help.

    In JSON mode that is ``{"command": ..., "subcommands": [...]}``, the names
    a caller can run next.
    """
    if wants_json():
        names = [name for name in ctx.command.list_commands(ctx)
                 if not getattr(ctx.command.get_command(ctx, name), 'hidden', False)]
        emit({'command': ctx.command_path.split(' ', 1)[-1], 'subcommands': names})
        return
    click.echo(ctx.get_help())


def echo_json(data):
    """Print ``data`` (a dict) as one compact JSON line on stdout.

    For a branch that already knows JSON is wanted: JSON mode, or the
    command's own ``--json``. Unlike ``emit(..., local_json=True)`` it does not
    switch the process to JSON mode, so a later command in the same process
    (the `lager terminal` REPL, a test) still prints text.
    """
    if not isinstance(data, dict):
        raise TypeError('JSON output must be a top-level object')
    click.echo(json.dumps(data, default=str))


def _truthy(value):
    return (value or '').strip().lower() not in ('', '0', 'false', 'no', 'off')


def prompts_allowed():
    """False when lager must never stop to ask a question.

    That is JSON mode (a prompt would corrupt the output an agent parses) or
    ``LAGER_NONINTERACTIVE=1``. Otherwise lager still prompts, reading the
    answer from stdin even when it is a pipe (``yes | lager ...``).
    """
    return resolve_mode() != 'json' and not _truthy(os.environ.get('LAGER_NONINTERACTIVE'))


def stdin_is_tty():
    """True when stdin is a terminal a human can type into."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):
        # A closed or detached stdin.
        return False


def stdout_is_tty():
    try:
        return sys.stdout is not None and sys.stdout.isatty()
    except (ValueError, OSError):
        return False


def confirmation_required_error(prompt=None):
    """The LagerError for a confirmation nobody is there to give."""
    from .errors import LagerError
    return LagerError(
        f'Confirmation required: {prompt}' if prompt else 'Confirmation required.',
        cause='This command asks before it acts, and there is no one to answer.',
        fixes=['Re-run with --yes once a human has approved this action.'],
        exit_code=exit_codes.CONFIRMATION_REQUIRED,
    )


def error_envelope(problem, *, exit_code=exit_codes.FAILURE, code=None,
                   cause=None, fixes=None, details=None):
    """The JSON error envelope as a dict.

    ``details`` is an optional object of facts about the failure, such as the
    instrument behind a ``bench_fault``. The key is left out when there are
    none, so every envelope without them is unchanged.
    """
    from . import __version__
    body = {
        'code': code or exit_codes.name_for(exit_code),
        'exit_code': exit_code,
        'problem': problem,
    }
    if cause:
        body['cause'] = cause
    body['fixes'] = list(fixes or [])
    if details:
        body['details'] = dict(details)
    body['lager_version'] = __version__
    return {'error': body}


def echo_error_envelope(problem, **kwargs):
    """Write the error envelope as one line on stderr."""
    click.echo(json.dumps(error_envelope(problem, **kwargs), default=str), err=True)


def warn(message, *, fixes=None):
    """Print a warning on stderr that does not stop the command.

    In JSON mode (or under a command's own ``--json``) it is one JSON line,
    ``{"warning": {"message": ..., "fixes": [...]}}``, so every line a caller
    reads from stderr parses as JSON next to the error envelope. Otherwise it
    is the message in yellow, with each fix on its own line.
    """
    message = str(message).strip()
    if errors_as_json():
        click.echo(json.dumps({'warning': {'message': message,
                                           'fixes': list(fixes or [])}},
                              default=str), err=True)
        return
    click.secho(message, fg='yellow', err=True)
    for fix in fixes or []:
        click.echo(f'  {fix}', err=True)


def echo_progress(event, **fields):
    """Write one progress line on stderr in JSON mode; nothing otherwise.

    The line is ``{"progress": {"event": <event>, ...fields}}``. A caller
    reading stderr line by line can tell it from the error envelope
    (``error``) and a warning (``warning``) by its one key. Text mode prints
    its own wording, so this is silent there.
    """
    if not errors_as_json():
        return
    body = {'event': event}
    body.update(fields)
    click.echo(json.dumps({'progress': body}, default=str), err=True)


def input_required_error(prompt=None):
    """The LagerError for a value prompt nobody is there to answer."""
    from .errors import LagerError
    text = str(prompt).strip().rstrip(':').strip() if prompt else ''
    return LagerError(
        f'Input required: {text}' if text else 'Input required.',
        cause='This command asks for a value, and there is no one to answer.',
        fixes=['Pass the value as an option. See the command --help.'],
        exit_code=exit_codes.USAGE,
    )


class guard_prompts:
    """Stop every Click prompt when prompts are not allowed.

    ``confirm()`` above is the helper commands should use, but many older
    commands call ``click.confirm`` and ``click.prompt`` directly. In JSON
    mode those would print the question on stdout, in the middle of the
    output an agent parses. Inside this block, while ``prompts_allowed()``
    is false, ``click.confirm`` fails with ``CONFIRMATION_REQUIRED`` (8) and
    ``click.prompt`` fails with ``USAGE`` (2), and neither prints anything.
    When prompts are allowed they behave as usual.
    """

    def __enter__(self):
        import click.termui as termui
        self._saved = (click.confirm, click.prompt, termui.confirm, termui.prompt)
        real_confirm, real_prompt = termui.confirm, termui.prompt

        def guarded_confirm(text, *args, **kwargs):
            if not prompts_allowed():
                raise confirmation_required_error(str(text).strip() or None)
            return real_confirm(text, *args, **kwargs)

        def guarded_prompt(text, *args, **kwargs):
            if not prompts_allowed():
                raise input_required_error(text)
            return real_prompt(text, *args, **kwargs)

        click.confirm = termui.confirm = guarded_confirm
        click.prompt = termui.prompt = guarded_prompt
        return self

    def __exit__(self, *exc):
        import click.termui as termui
        click.confirm, click.prompt, termui.confirm, termui.prompt = self._saved
        return False


def confirm(prompt, *, yes=False, default=False, declined_message='Aborting', err=None):
    """Ask the human to approve an action; return only if they do.

    * ``yes`` true (the command's ``--yes`` flag): approve without asking.
    * Prompts not allowed (JSON mode, ``LAGER_NONINTERACTIVE``): fail with
      ``CONFIRMATION_REQUIRED`` (8) without printing the prompt.
    * stdin ends before an answer: also ``CONFIRMATION_REQUIRED``.
    * The human answers "no": print ``declined_message`` and exit
      ``DECLINED`` (7).
    * Under a command's own ``--json`` (or ``err=True``), the question and a
      "no" go to stderr, keeping stdout for the JSON object. With no terminal
      on stdin as well, the question is a JSON warning line, so every stderr
      line stays JSON, and the answer is read from stdin.
    """
    if yes:
        return True
    if not prompts_allowed():
        raise confirmation_required_error(prompt)
    # Under a command's own --json, stdout is for the one JSON object: the
    # question and a "no" go to stderr.
    to_stderr = errors_as_json() if err is None else err
    if to_stderr and errors_as_json() and not stdin_is_tty():
        warn(f'{prompt} [{"Y/n" if default else "y/N"}]')
        reply = click.get_text_stream('stdin').readline()
        if not reply:
            raise confirmation_required_error(prompt)
        reply = reply.strip().lower()
        answer = reply in ('y', 'yes') if reply else default
        if answer:
            return True
        if declined_message:
            click.echo(declined_message, err=True)
        raise click.exceptions.Exit(exit_codes.DECLINED)
    try:
        answer = click.confirm(prompt, default=default, err=to_stderr)
    except click.Abort as exc:
        # End of input (EOFError as context) rather than Ctrl-C at a terminal.
        if isinstance(exc.__context__, EOFError) and not stdin_is_tty():
            raise confirmation_required_error(prompt) from None
        raise
    if answer:
        return True
    if declined_message:
        click.echo(declined_message, err=to_stderr)
    raise click.exceptions.Exit(exit_codes.DECLINED)
