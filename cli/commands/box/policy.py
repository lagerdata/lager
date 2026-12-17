# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.commands.box.policy

    ``lager policy``: show, check and set a box's bench policy.

    The policy says what may change on the bench without a human approving
    each step (see ``box/lager/policy.py``). A human signs it with a key only
    they can unlock, and the box enforces it for every caller.

    How "a human" is proven: the signing key has a passphrase, and
    ``ssh-keygen`` asks for it on the terminal. An agent has no terminal to
    type into, and no passphrase. So ``init``, ``set`` and ``clear`` refuse to
    run without a terminal, and refuse a key that has no passphrase. Never load
    the policy key into ``ssh-agent``: anything that can reach the agent could
    then sign.

    The signed files go to ``~/.lager/policy/`` on the box host over SSH. The
    container mounts that directory read-only, so nothing on the box can change
    them.
"""

import base64
import datetime as _dt
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile

import click

from ... import exit_codes
from ...agent import policy as policy_doc
from ...core.net_group import BoxCommand
from ...output import json_flag_default

DEFAULT_KEY = os.path.join('~', '.lager', 'policy_key')
REMOTE_DIR = '$HOME/.lager/policy'
_DURATION = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*([smhd])\s*$')


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def parse_duration(text):
    """``'8h'`` -> timedelta. Units s, m, h, d."""
    match = _DURATION.match(text or '')
    if not match:
        raise click.BadParameter(f"{text!r} is not a duration such as 30m, 8h or 2d")
    value, unit = float(match.group(1)), match.group(2)
    return _dt.timedelta(seconds=value * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[unit])


def _error(problem, *, cause=None, fixes=None, exit_code=exit_codes.FAILURE):
    from ...errors import LagerError
    return LagerError(problem, cause=cause, fixes=fixes, exit_code=exit_code)


def _require_terminal(what):
    """Refuse unless a human is at a terminal to type the key's passphrase."""
    from ...output import stdin_is_tty
    if not stdin_is_tty():
        raise _error(
            f'lager policy {what} needs a human at a terminal.',
            cause=('It signs the bench policy with a key whose passphrase is typed at the '
                   'terminal. That is how the box knows a human approved the policy.'),
            fixes=[f'A human runs lager policy {what} in their own terminal.'],
            exit_code=exit_codes.CONFIRMATION_REQUIRED,
        )


def _ssh_keygen():
    path = shutil.which('ssh-keygen')
    if path is None:
        raise _error('ssh-keygen was not found.',
                     cause='lager policy signs with ssh-keygen (OpenSSH 8.1 or later).',
                     fixes=['Install OpenSSH, then run the command again.'],
                     exit_code=exit_codes.NOT_SUPPORTED)
    return path


def key_has_passphrase(key_path):
    """False when the private key opens with an empty passphrase."""
    proc = subprocess.run([_ssh_keygen(), '-y', '-P', '', '-f', key_path],
                          capture_output=True, text=True, check=False)
    return proc.returncode != 0


def key_fingerprint(public_key_path):
    proc = subprocess.run([_ssh_keygen(), '-l', '-E', 'sha256', '-f', public_key_path],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise _error(f'Cannot read the public key {public_key_path}.', cause=proc.stderr.strip())
    return proc.stdout.split()[1]


def _check_key(key_path):
    key_path = os.path.expanduser(key_path)
    if not os.path.exists(key_path):
        raise _error(f'No policy key at {key_path}.',
                     fixes=['Run lager policy init --box BOX first.'],
                     exit_code=exit_codes.NOT_FOUND)
    if not key_has_passphrase(key_path):
        raise _error(
            f'The policy key {key_path} has no passphrase.',
            cause=('Without one, anything that can read the file -- an agent included -- '
                   'can sign a policy.'),
            fixes=[f'Add one: ssh-keygen -p -f {key_path}'],
        )
    return key_path


def sign(document_bytes, key_path):
    """The armored SSH signature over ``document_bytes`` (asks for the passphrase)."""
    with tempfile.TemporaryDirectory(prefix='lager-policy-') as tmp:
        path = os.path.join(tmp, 'policy.json')
        with open(path, 'wb') as handle:
            handle.write(document_bytes)
        # No capture of stdin/stderr: ssh-keygen asks for the passphrase on the
        # terminal itself, and lager never sees it.
        proc = subprocess.run([_ssh_keygen(), '-q', '-Y', 'sign', '-f', key_path,
                               '-n', policy_doc.NAMESPACE, path], check=False)
        if proc.returncode != 0:
            raise _error('Signing the policy failed.', cause='ssh-keygen -Y sign did not finish.')
        with open(path + '.sig', 'r', encoding='ascii') as handle:
            return handle.read()


def _write_remote(box_ip, files, *, append_signer=None, replace_signers=False):
    """Write ``files`` ({name: bytes}) into the box host's policy directory.

    Each file goes to a temporary name first and is renamed into place, the
    signature before the document, so the box never reads a half-written file.
    A moment where document and signature do not match reads as an invalid
    policy, which refuses rather than allows.
    """
    from ._ssh import default_ssh_runner
    lines = ['set -e', f'd="{REMOTE_DIR}"', 'mkdir -p "$d"', 'chmod 755 "$d"']
    order = sorted(files, key=lambda name: 0 if name.endswith('.sig') else 1)
    for name in order:
        encoded = base64.b64encode(files[name]).decode('ascii')
        tmp = f'"$d/.{name}.tmp"'
        lines.append(f"printf %s {shlex.quote(encoded)} | base64 -d > {tmp}")
        lines.append(f'chmod 644 {tmp}')
        lines.append(f'mv -f {tmp} "$d/{name}"')
    if append_signer is not None:
        quoted = shlex.quote(append_signer)
        if replace_signers:
            lines.append(f'printf "%s\\n" {quoted} > "$d/.allowed_signers.tmp"')
            lines.append('chmod 644 "$d/.allowed_signers.tmp"')
            lines.append('mv -f "$d/.allowed_signers.tmp" "$d/allowed_signers"')
        else:
            lines.append(f'grep -qxF {quoted} "$d/allowed_signers" 2>/dev/null || '
                         f'printf "%s\\n" {quoted} >> "$d/allowed_signers"')
            lines.append('chmod 644 "$d/allowed_signers"')
    rc, _out, err = default_ssh_runner(box_ip, '\n'.join(lines), timeout=60)
    if rc != 0:
        from ._ssh import strip_ssh_banner
        raise _error('Could not write the policy to the box over SSH.',
                     cause=strip_ssh_banner(err) or f'ssh exited {rc}.',
                     fixes=['Check SSH access: lager ssh-setup --box BOX'],
                     exit_code=exit_codes.UNREACHABLE if rc == 255 else exit_codes.FAILURE)


def _box_get(ctx, box_ip, display, path):
    import requests
    from ...box_storage import _check_gateway, _gateway_kwargs
    try:
        response = requests.get(f'http://{box_ip}:9000{path}', timeout=10,
                                **_gateway_kwargs(box_ip))
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        from ...errors import connection_error
        raise connection_error(exc, host=display)
    return _check_gateway(response, box_ip)


def fetch_policy(ctx, box_ip, display):
    """``GET /policy``. Raises not_supported on a box that predates it."""
    response = _box_get(ctx, box_ip, display, '/policy')
    if response.status_code == 404:
        raise _error(f'{display} does not support a bench policy.',
                     cause='The box runs a lager version from before bench policies.',
                     fixes=[f'Update the box: lager update --box {display}'],
                     exit_code=exit_codes.NOT_SUPPORTED)
    if response.status_code != 200:
        raise _error(f'{display} answered GET /policy with HTTP {response.status_code}.')
    return response.json()


def fetch_nets(ctx, box_ip, display):
    response = _box_get(ctx, box_ip, display, '/nets/list')
    if response.status_code != 200:
        raise _error(f'{display} answered GET /nets/list with HTTP {response.status_code}.')
    nets = response.json()
    return nets if isinstance(nets, list) else []


def complete_document(draft, *, box_name, serial, issuer, saved_nets, now=None,
                      expires=None):
    """The full document from a draft: the human's choices plus what lager fills in."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    doc = {
        'schema': policy_doc.SCHEMA,
        'mode': draft.get('mode', 'supervised'),
        'box': box_name,
        'serial': serial,
        'issued_at': policy_doc.format_time(now),
        'source': 'local',
        'issuer': issuer,
        'nets': draft.get('nets') or {},
        'protected': draft.get('protected') or [],
        'python': draft.get('python') or {},
        'net_bindings': policy_doc.build_bindings(saved_nets),
        'safe_state': None,
    }
    if draft.get('expires_at'):
        doc['expires_at'] = draft['expires_at']
    elif expires is not None:
        doc['expires_at'] = policy_doc.format_time(now + expires)
    elif doc['mode'] != 'supervised':
        doc['expires_at'] = policy_doc.format_time(now + policy_doc.DEFAULT_LIFETIME)
    return doc


def describe(doc):
    """The lines a human reads before signing."""
    lines = [f"Mode:       {doc['mode']}"]
    if doc.get('expires_at'):
        lines.append(f"Expires:    {doc['expires_at']}")
    python = doc.get('python') or {}
    if doc['mode'] != 'supervised':
        allowed = python.get('allowed')
        if allowed is None:
            allowed = doc['mode'] == 'autonomous'
        lines.append(f"Scripts:    {'allowed' if allowed else 'not allowed'}"
                     + (f", at most {python['max_job_seconds']:g} s"
                        if python.get('max_job_seconds') else ''))
    if doc['mode'] == 'envelope':
        lines.append('Allowed:')
        for net, actions in sorted((doc.get('nets') or {}).items()):
            lines.append(f"  {net}: {', '.join(actions) if actions else '(nothing)'}")
        if not doc.get('nets'):
            lines.append('  (nothing: every action except turning outputs off is refused)')
    elif doc['mode'] == 'autonomous':
        lines.append('Allowed:    every action, on every net that is not protected')
    lines.append('Protected:  ' + (', '.join(doc.get('protected') or []) or '(none)'))
    lines.append('Nets bound (address and limits as signed now):')
    for name, binding in sorted((doc.get('net_bindings') or {}).items()):
        detail = f"{binding.get('role')}"
        if binding.get('address'):
            detail += f" at {binding['address']}"
        if binding.get('channel') is not None:
            detail += f" ch {binding['channel']}"
        if binding.get('safety_limits'):
            detail += f", limits {json.dumps(binding['safety_limits'], sort_keys=True)}"
        lines.append(f'  {name}: {detail}')
    return lines


def _read_draft(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            text = handle.read()
    except OSError as exc:
        raise _error(f'Cannot read {path}.', cause=str(exc), exit_code=exit_codes.NOT_FOUND)
    try:
        draft = json.loads(text)
    except ValueError:
        import yaml
        try:
            draft = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise _error(f'{path} is neither JSON nor YAML.', cause=str(exc),
                         exit_code=exit_codes.USAGE)
    if not isinstance(draft, dict):
        raise _error(f'{path} must hold an object.', exit_code=exit_codes.USAGE)
    return draft


def _draft_from_options(draft, mode, allow, protect, python, max_job_seconds):
    draft = dict(draft or {})
    if mode:
        draft['mode'] = mode
    if allow:
        nets = dict(draft.get('nets') or {})
        for item in allow:
            if '=' not in item:
                raise click.BadParameter(f"{item!r}: use NET=ACTION[,ACTION...]",
                                         param_hint='--allow')
            net, actions = item.split('=', 1)
            nets[net.strip()] = [a.strip() for a in actions.split(',') if a.strip()]
        draft['nets'] = nets
    if protect:
        draft['protected'] = sorted(set(draft.get('protected') or []) | set(protect))
    if python is not None or max_job_seconds is not None:
        block = dict(draft.get('python') or {})
        if python is not None:
            block['allowed'] = python
        if max_job_seconds is not None:
            block['max_job_seconds'] = max_job_seconds
        draft['python'] = block
    return draft


def _check(doc, saved_nets):
    try:
        policy_doc.validate_document(doc)
    except policy_doc.PolicyDocumentError as exc:
        raise _error(f'The policy is not valid: {exc}', exit_code=exit_codes.USAGE)
    missing = policy_doc.unknown_nets(doc, [n.get('name') for n in saved_nets
                                            if isinstance(n, dict)])
    if missing:
        raise _error(f"The policy names nets this box does not have: {', '.join(missing)}",
                     fixes=['Check the names with: lager nets --box BOX'],
                     exit_code=exit_codes.NOT_FOUND)


def _install(ctx, box_ip, display, doc, key_path, *, signer_line=None, replace_signers=False,
             as_json=False):
    from ...output import emit
    document_bytes = policy_doc.canonical_bytes(doc)
    signature = sign(document_bytes, key_path)
    _write_remote(box_ip, {'policy.json': document_bytes,
                           'policy.json.sig': signature.encode('ascii')},
                  append_signer=signer_line, replace_signers=replace_signers)
    expected = 'sha256:' + hashlib.sha256(document_bytes).hexdigest()
    live = fetch_policy(ctx, box_ip, display)
    if live.get('state') == 'none':
        raise _error(f'{display} does not read the policy that was written.',
                     cause=('The box container was started before bench policies existed, so '
                            'the policy directory is not mounted.'),
                     fixes=[f'Update the box: lager update --box {display}'],
                     exit_code=exit_codes.NOT_SUPPORTED)
    if live.get('hash') != expected or live.get('state') == 'invalid':
        raise _error(f'{display} did not accept the policy.',
                     cause=live.get('error') or 'The box reports a different policy.')
    if as_json:
        emit({k: live.get(k) for k in ('state', 'mode', 'hash', 'serial', 'expires_at',
                                       'issuer', 'source')})
        return
    click.secho(f"Bench policy on {display}: {live.get('mode')} "
                f"(serial {live.get('serial')}, {live.get('hash')})", fg='green')


def _resolve(ctx, box):
    from ...box_storage import resolve_and_validate_box_with_name
    box_ip, box_name = resolve_and_validate_box_with_name(ctx, box)
    return box_ip, box_name or box_ip


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

@click.group(name='policy')
def policy():
    """Show, check and set the box's bench policy.

    The bench policy says what agents (and everyone else) can change on a box
    without a human approving each step. Modes: supervised (the default: ask
    first), envelope (only the listed actions), autonomous (everything but
    protected nets). The box enforces it, and a refusal exits 11.
    """


@policy.command('show', cls=BoxCommand)
@click.pass_context
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the result as one JSON object.')
def show(ctx, box, as_json):
    """Show the bench policy in force on a box."""
    from ...output import emit, wants_json
    from ...box_storage import resolve_and_validate_box_with_name
    as_json = wants_json(as_json)
    box_ip, box_name = resolve_and_validate_box_with_name(ctx, box, read_only=True)
    display = box_name or box_ip
    live = fetch_policy(ctx, box_ip, display)
    if as_json:
        emit(live)
        return
    state = live.get('state')
    if state == 'none':
        click.echo(f'{display}: no bench policy (supervised: agents ask before each change).')
        return
    click.echo(f"{display}: {live.get('mode')} ({state})")
    if state == 'invalid':
        click.secho(f"  The policy is invalid: {live.get('error')}", fg='red')
        click.echo('  Every action is refused except turning outputs off.')
        return
    click.echo(f"  serial {live.get('serial')}, signed by {live.get('issuer')}, "
               f"{live.get('hash')}")
    if live.get('document'):
        for line in describe(live['document']):
            click.echo('  ' + line)


@policy.command('validate', cls=BoxCommand)
@click.pass_context
@click.argument('draft_file', type=click.Path(dir_okay=False))
@click.option('--box', required=False, help='Also check the net names against this box')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the result as one JSON object.')
def validate(ctx, draft_file, box, as_json):
    """Check a policy draft without signing or installing it.

    The draft is JSON or YAML with any of: mode, nets, protected, python,
    expires_at. lager fills in the rest when you run lager policy set.
    """
    from ...output import emit, wants_json
    as_json = wants_json(as_json)
    draft = _read_draft(draft_file)
    saved = []
    if box:
        from ...box_storage import resolve_and_validate_box_with_name
        box_ip, box_name = resolve_and_validate_box_with_name(ctx, box, read_only=True)
        saved = fetch_nets(ctx, box_ip, box_name or box_ip)
    doc = complete_document(draft, box_name=box or '', serial=0, issuer='',
                            saved_nets=saved)
    try:
        policy_doc.validate_document(doc)
    except policy_doc.PolicyDocumentError as exc:
        raise _error(f'The policy is not valid: {exc}', exit_code=exit_codes.USAGE)
    missing = policy_doc.unknown_nets(doc, [n.get('name') for n in saved]) if box else []
    if missing:
        raise _error(f"The policy names nets {box} does not have: {', '.join(missing)}",
                     exit_code=exit_codes.NOT_FOUND)
    if as_json:
        emit({'valid': True, 'mode': doc['mode'], 'expires_at': doc.get('expires_at')})
        return
    click.echo('The policy is valid.')
    for line in describe(doc):
        click.echo('  ' + line)


@policy.command('init', cls=BoxCommand)
@click.pass_context
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--key', 'key_path', default=DEFAULT_KEY, show_default=True,
              help='Policy signing key. Created, with a passphrase, if it does not exist.')
@click.option('--replace-signers', is_flag=True,
              help='Make this key the only one the box accepts, dropping any others.')
def init(ctx, box, key_path, replace_signers):
    """Pin your policy key on a box and install a supervised policy.

    Run once per box, by a human at a terminal. The box then accepts only
    policies signed with this key. Nothing changes for anyone until you run
    lager policy set.
    """
    _require_terminal('init')
    box_ip, display = _resolve(ctx, box)
    key_path = os.path.expanduser(key_path)
    if not os.path.exists(key_path):
        os.makedirs(os.path.dirname(key_path) or '.', mode=0o700, exist_ok=True)
        click.echo(f'Creating the policy key {key_path}. Choose a passphrase that agents '
                   'do not know, and do not add this key to ssh-agent.')
        proc = subprocess.run([_ssh_keygen(), '-t', 'ed25519', '-f', key_path,
                               '-C', 'lager-policy'], check=False)
        if proc.returncode != 0:
            raise _error('ssh-keygen could not create the key.')
    _check_key(key_path)
    public = key_path + '.pub'
    with open(public, 'r', encoding='ascii') as handle:
        key_type, key_b64 = handle.read().split()[:2]
    signer_line = f'lager-policy namespaces="{policy_doc.NAMESPACE}" {key_type} {key_b64}'

    live = fetch_policy(ctx, box_ip, display)
    saved = fetch_nets(ctx, box_ip, display)
    doc = complete_document({'mode': 'supervised'}, box_name=display,
                            serial=int(live.get('serial') or 0) + 1,
                            issuer=key_fingerprint(public), saved_nets=saved)
    _check(doc, saved)
    for line in describe(doc):
        click.echo(line)
    from ...output import confirm
    confirm(f'Pin this key on {display} and install a supervised policy?', default=True)
    _install(ctx, box_ip, display, doc, key_path, signer_line=signer_line,
             replace_signers=replace_signers)


@policy.command('set', cls=BoxCommand)
@click.pass_context
@click.argument('draft_file', required=False, type=click.Path(dir_okay=False))
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--mode', type=click.Choice(policy_doc.MODES), help='supervised, envelope or autonomous')
@click.option('--allow', multiple=True, metavar='NET=ACTION[,ACTION]',
              help='Envelope: allow these actions on a net. Repeatable.')
@click.option('--protect', multiple=True, metavar='NET',
              help='Never touch this net, in any mode. Repeatable.')
@click.option('--python/--no-python', 'python', default=None,
              help='Whether lager python scripts can run (envelope and autonomous).')
@click.option('--max-job-seconds', type=click.FloatRange(min=1), default=None,
              help='Longest lager python job allowed; a job must pass --timeout up to this.')
@click.option('--expires', 'expires', default=None, metavar='DURATION',
              help='How long the policy lasts, such as 8h or 2d (default 8h, at most 7d).')
@click.option('--key', 'key_path', default=DEFAULT_KEY, show_default=True,
              help='Policy signing key.')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the result as one JSON object.')
def set_policy(ctx, draft_file, box, mode, allow, protect, python, max_job_seconds, expires,
               key_path, as_json):
    """Sign and install a bench policy on a box.

    Start from a draft file, options, or both (options win). lager binds every
    saved net's address and safety limits into the signed policy, shows you
    the result, and asks before signing. A human runs this at a terminal.
    """
    from ...output import wants_json
    as_json = wants_json(as_json)
    _require_terminal('set')
    key_path = _check_key(key_path)
    box_ip, display = _resolve(ctx, box)
    draft = _read_draft(draft_file) if draft_file else {}
    draft = _draft_from_options(draft, mode, allow, protect, python, max_job_seconds)
    if 'mode' not in draft:
        raise click.UsageError('Give --mode, or a draft file with a mode.')
    live = fetch_policy(ctx, box_ip, display)
    if live.get('state') == 'none':
        raise _error(f'{display} has no policy key pinned yet.',
                     fixes=[f'Run lager policy init --box {display} first.'],
                     exit_code=exit_codes.NOT_FOUND)
    saved = fetch_nets(ctx, box_ip, display)
    doc = complete_document(draft, box_name=display,
                            serial=int(live.get('serial') or 0) + 1,
                            issuer=key_fingerprint(key_path + '.pub'), saved_nets=saved,
                            expires=parse_duration(expires) if expires else None)
    _check(doc, saved)
    for line in describe(doc):
        click.echo(line, err=as_json)
    from ...output import confirm
    confirm(f'Sign and install this policy on {display}?', default=False)
    _install(ctx, box_ip, display, doc, key_path, as_json=as_json)


@policy.command('clear', cls=BoxCommand)
@click.pass_context
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--key', 'key_path', default=DEFAULT_KEY, show_default=True,
              help='Policy signing key.')
def clear(ctx, box, key_path):
    """Return a box to supervised mode with no protected nets.

    Signs and installs a plain supervised policy. To stop the box checking
    policies at all, delete the files in ~/.lager/policy on the box host over
    SSH (keep the directory: the container reads it through a mount).
    """
    _require_terminal('clear')
    key_path = _check_key(key_path)
    box_ip, display = _resolve(ctx, box)
    live = fetch_policy(ctx, box_ip, display)
    saved = fetch_nets(ctx, box_ip, display)
    doc = complete_document({'mode': 'supervised'}, box_name=display,
                            serial=int(live.get('serial') or 0) + 1,
                            issuer=key_fingerprint(key_path + '.pub'), saved_nets=saved)
    _check(doc, saved)
    from ...output import confirm
    confirm(f'Return {display} to supervised mode?', default=True)
    _install(ctx, box_ip, display, doc, key_path)
