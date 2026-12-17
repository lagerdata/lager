# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.commands.box.hello

    Test box connectivity and show version
"""
import click
from ...output import json_flag_default
import requests
from ...box_storage import resolve_and_validate_box_with_name
from ...core.net_group import BoxCommand
from ...core.utils import looks_like_release_tag
from ...core.net_helpers import json_object


def _ref_suffix(box_ref, box_version=None):
    """Render `/status`'s `ref` next to the version, flagged when it is not a
    release tag.

    A box on the release tag of the version it reports reads `(release)`.
    `0.52.0 (v0.52.0@b73aa66)` repeats the version and adds a SHA that a tag
    already pins, so the full ref is kept for the cases where it says
    something: a branch or commit, or a tag that does not match the version.

    Version alone cannot answer "what is this box running": a branch not yet
    bumped past the last release declares the same `__version__` as the
    release tag, so a box on `main` and a box on the tag print identically.
    That is issue #266, and the failure mode it produced is someone running a
    test against a box they believe is on the release and getting a green
    result for unreleased code.

    Returns '' for a box that reports no ref -- one that predates
    /etc/lager/ref -- so an older box reads exactly as it did before rather
    than gaining a scary-looking blank.

    A box deployed with ``--fork`` records ``<owner>/<repo>:<ref>@<sha>`` and
    is always flagged, even on a release-shaped ref: a fork's ``v0.52.0`` is
    whatever that fork tagged, not the release.
    """
    if not box_ref:
        return ''
    ref_name = str(box_ref).split('@', 1)[0]
    if ':' in ref_name:
        return ' ' + click.style(f'({box_ref} -- fork build, not a release)', fg='yellow')
    if looks_like_release_tag(ref_name):
        if box_version and ref_name == f'v{str(box_version).lstrip("v")}':
            return ' (release)'
        return f' ({box_ref})'
    return ' ' + click.style(f'({box_ref} -- not a release build)', fg='yellow')


def _release_kind(box_ref):
    """Classify `/status`'s ref for JSON: release / fork / not_release / None."""
    if not box_ref:
        return None
    ref_name = str(box_ref).split('@', 1)[0]
    if ':' in ref_name:
        return 'fork'
    if looks_like_release_tag(ref_name):
        return 'release'
    return 'not_release'


def _policy_line(box_policy):
    """The text-mode line for the bench policy; '' when none is set.

    A box with no policy prints exactly what it printed before.
    """
    if not box_policy or box_policy.get('state') in (None, 'none'):
        return ''
    state = box_policy.get('state')
    mode = box_policy.get('mode') or 'supervised'
    if state == 'invalid':
        return 'Policy: ' + click.style('invalid -- only turning outputs off is allowed', fg='red')
    if state == 'expired':
        return f'Policy: {mode} (expired at {box_policy.get("expires_at")})'
    until = f' until {box_policy["expires_at"]}' if box_policy.get('expires_at') else ''
    return f'Policy: {mode}{until}'


@click.command(cls=BoxCommand)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the result as one JSON object.')
def hello(ctx, box, as_json):
    """Test box connectivity and show version"""
    from ...output import emit, wants_json
    as_json = wants_json(as_json)

    # Resolve and validate the box
    # Read-only: proceeds under another holder's lock, with a note.
    resolved_box, box_name = resolve_and_validate_box_with_name(ctx, box, read_only=True)
    display_name = box_name or resolved_box

    # Port for the box HTTP API
    port = 9000

    # Display header
    if not as_json:
        click.echo()
        click.echo(f'Box: {display_name}')
        click.echo(f'IP: {resolved_box}')

    try:
        # Bearer header for gateway-fronted boxes ({} for plain boxes); a
        # denial raises the actionable `lager login` error via the checker.
        from ...box_storage import _check_gateway, _gateway_kwargs
        auth = _gateway_kwargs(resolved_box)

        # /status on :9000 reports the box version (read from /etc/lager/version)
        version_url = f'http://{resolved_box}:{port}/status'
        version_response = requests.get(version_url, timeout=10, **auth)
        version_response = _check_gateway(version_response, resolved_box)

        box_version = None
        box_ref = None
        box_policy = None
        if version_response.status_code == 200:
            # An HTML page, an array or null reads as an unknown version.
            data = json_object(version_response) or {}
            box_version = data.get('version') or data.get('box_version')
            if box_version == 'unknown':
                box_version = None
            # Absent on a box that predates /etc/lager/ref, so this stays
            # None rather than displaying a placeholder that would read as
            # "no ref recorded" on a box that simply cannot report one.
            box_ref = data.get('ref')
            # The bench policy: {state, mode, hash, ...}. Absent (None) on a
            # box that predates bench policies, which behaves as supervised.
            box_policy = data.get('policy') if isinstance(data.get('policy'), dict) else None

        if not as_json:
            if box_version:
                click.echo(f'Version: {box_version}{_ref_suffix(box_ref, box_version)}')
            else:
                click.echo(f'Version: {click.style("Unknown", fg="yellow")}')
            policy_line = _policy_line(box_policy)
            if policy_line:
                click.echo(policy_line)

        # Test connectivity with /hello endpoint
        hello_url = f'http://{resolved_box}:{port}/hello'
        hello_response = requests.get(hello_url, timeout=10, **auth)
        hello_response = _check_gateway(hello_response, resolved_box)

    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        from ...errors import connection_error
        raise connection_error(e, host=display_name)

    online = hello_response.status_code == 200
    if as_json:
        emit({
            'box': box_name,
            'ip': resolved_box,
            'version': box_version,
            'ref': box_ref,
            'ref_kind': _release_kind(box_ref),
            'online': online,
            'http_status': hello_response.status_code,
            # What an agent may do here without asking. null on a box that
            # predates bench policies (supervised).
            'policy': box_policy,
        })
        return

    click.echo()
    if online:
        click.secho(f'{display_name} is online and responding!', fg='green')
    else:
        click.secho(f'{display_name} responded with HTTP {hello_response.status_code}', fg='yellow')
    click.echo()
