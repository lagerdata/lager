# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.commands.utility.update

    Update box code from GitHub repository

    Migrated from cli/update/commands.py to cli/commands/utility/update.py.
"""
import click
from click.exceptions import Abort, Exit
import requests
import collections
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import sys
import uuid
from ...box_storage import (
    RELEASE_RETRY_SECONDS,
    auto_lock_acquire_for_command,
    get_box_user,
    resolve_and_validate_box,
)
from ...context import get_default_box
from ...core.param_types import NetworkParamType
from ...core.utils import looks_like_release_tag
from ...core.ssh_utils import get_ssh_connection_pool
from ..box._host_ops import (
    BOXCFG_SUDOERS_MARKER,
    apt_install,
    boxcfg_sudoers_bootstrap_cmd,
    ensure_host_packages,
    host_packages_probe_snippet,
    is_valid_unix_username,
    upgrade_ca_certificates,
)
from ..box._gateway import (
    GATEWAY_QUERY,
    START_BOX_PORT_CONFLICT,
    parse_gateway_query,
    warn_gateway_without_config,
)
from ..box._ssh import (
    box_accepts_a_password,
    box_has_control_plane,
    remove_lager_box_key,
    ensure_lager_box_keypair,
    key_installed_on_box,
    working_identity_args,
)
# One implementation of the registration warning, shared with ssh-setup.
# ssh_setup imports only from .box._ssh and the error/storage modules, so this
# direction introduces no cycle.
from ..box.ssh_setup import register_or_warn
from ._host_cli import (
    HOST_CLI_PROBE_SNIPPET,
    HOST_VENV_APT_CMD,
    host_cli_check_status,
    host_cli_failure_message,
    host_cli_install_cmd,
    host_cli_reconcile_action,
    host_python_supported,
)
from ...errors import LagerError


#: A full git commit SHA. Only the full 40 is accepted: a short prefix cannot
#: be told apart from a branch name, and the caller that needs this (CI pinning a
#: bench run to its own commit) always has the full value. Case-insensitive on
#: input and lowercased on output, because git accepts either while
#: `github.sha` is lowercase.
_COMMIT_SHA_RE = re.compile(r'^[0-9a-fA-F]{40}$')


def resolve_version_ref(target_version):
    """Resolve a ``--version`` value to the git refs used to update a box.

    A semver version — with or without a leading ``v`` (e.g. ``0.18.5`` or
    ``v0.18.5``), including common pre-release suffixes (``-rc1``, ``-beta2``,
    ``-alpha``, ``-preview``) — resolves to the release **tag** ``vX.Y.Z``.
    Version branches (the bare ``X.Y.Z`` refs) are deprecated in favour of tags;
    see RELEASE_PROCESS.md.

    A full 40-character commit SHA resolves to itself. This is what lets CI pin a
    run to the commit it checked out rather than to a moving branch: ``main`` is
    re-resolved against ``origin/main`` on every probe, so a merge landing
    mid-run makes the box read as stale when it is running exactly the commit
    under test (#326). Only the full 40 is accepted -- a short prefix cannot be
    told apart from a branch name, and every caller that needs this has the full
    SHA (``github.sha``). A branch whose name is literally 40 hex characters
    would be shadowed; that is the documented cost.

    Any other value (``main``, ``staging``, a feature branch, or a custom suffix
    like ``-notes``) is treated as a branch and resolves to ``origin/<name>``.

    Returns ``(checkout, reset, fetch)``:
    - ``checkout`` — ref for ``git checkout -f`` (and display): the tag, or the branch name.
    - ``reset``    — ref for ``git reset --hard`` / ``git rev-list``: the tag, or ``origin/<branch>``.
    - ``fetch``    — argument for ``git fetch origin``. For tags this is an explicit
      refspec (``refs/tags/<tag>:refs/tags/<tag>``) so the tag is created as a local
      ref; ``git fetch origin <tag>`` alone only sets FETCH_HEAD, leaving
      ``git rev-list``/``git checkout <tag>`` unable to resolve it. For branches it
      is just the branch name (``origin/<branch>`` is updated via the default refspec).
      A SHA needs no refspec: fetching it puts the object in the local store, and
      a raw object id resolves for ``rev-list``/``checkout`` with no local ref
      pointing at it -- which is exactly what a tag NAME lacks, and why tags need
      the explicit refspec above.
    """
    m = re.match(r'^v?(\d+\.\d+\.\d+(?:-(?:rc|alpha|beta|preview)\d*)?)$', target_version)
    if m:
        tag = f'v{m.group(1)}'
        return tag, tag, f'refs/tags/{tag}:refs/tags/{tag}'
    if _COMMIT_SHA_RE.match(target_version):
        sha = target_version.lower()
        return sha, sha, sha
    return target_version, f'origin/{target_version}', target_version


#: ``<owner>/<repo>`` for ``--fork``. GitHub owner names are 1-39 alphanumerics
#: or hyphens and cannot start with a hyphen; repo names are alphanumerics plus
#: ``.``, ``_`` and ``-``. The value is interpolated into a URL that runs inside
#: a remote shell command, so anything else -- a full URL, a path, whitespace,
#: shell metacharacters -- is refused rather than escaped.
_FORK_RE = re.compile(r'([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})')

#: A ``--version`` that can be fetched from a fork. Same reason as _FORK_RE: it
#: is interpolated into the box's shell. Covers every branch, tag and SHA shape
#: in practical use (``main``, ``de/my-branch``, ``v0.61.0-rc1``). Always used
#: with ``fullmatch`` -- ``$`` would accept a trailing newline.
_FORK_VERSION_RE = re.compile(r'[A-Za-z0-9._/-]+')

#: Private ref namespace a fork is fetched into. Deliberately NOT a remote:
#: once ``refs/remotes/fork/main`` sits next to ``refs/remotes/origin/main``,
#: a later plain ``git checkout -f main`` (no local ``main`` branch) refuses
#: with "matched multiple remote-tracking branches", breaking every ordinary
#: update after a fork deploy. Refs under ``refs/lager/`` are invisible to
#: checkout's remote-branch guessing, and tags land here too so a fork's
#: ``vX.Y.Z`` can never overwrite the real ``refs/tags/vX.Y.Z``.
_FORK_REF_NS = 'refs/lager/fork'


def validate_fork(value):
    """Parse a ``--fork`` value into ``(owner, repo)``.

    Accepts only ``<owner>/<repo>`` (e.g. ``octocat/lager``). Raises
    ``click.BadParameter`` for anything else, including a full URL.
    """
    m = _FORK_RE.fullmatch(value or '')
    if not m or m.group(2) in ('.', '..'):
        raise click.BadParameter(
            f'{value!r} is not a GitHub fork. Use <owner>/<repo>, '
            'e.g. --fork octocat/lager.',
            param_hint="'--fork'",
        )
    return m.group(1), m.group(2)


def fork_url(owner, repo):
    """HTTPS clone URL of a GitHub fork."""
    return f'https://github.com/{owner}/{repo}.git'


def fork_ref_label(fork, target_version):
    """Value recorded in /etc/lager/ref (before ``@<sha>``) for a deploy.

    ``<owner>/<repo>:<ref>`` for a fork, so nothing that reads the box -- `lager
    hello`, /status -- can mistake fork code for the lagerdata ref of the same
    name. The bare ref otherwise, unchanged from before ``--fork`` existed.
    """
    return f'{fork}:{target_version}' if fork else target_version


def resolve_fork_version_ref(target_version):
    """``resolve_version_ref`` for a ``--fork`` deploy.

    Returns ``(display, ref, fetch)``:
    - ``display`` -- the normalised version as the user names it (tag ``vX.Y.Z``,
      lowercased SHA, or branch name), for messages and /etc/lager/ref.
    - ``ref``     -- what to check out (detached) and reset to: a ref under
      ``refs/lager/fork/`` for a branch or tag, or the SHA itself.
    - ``fetch``   -- the argument for ``git fetch <fork-url> --force``: a
      forced refspec into the private namespace, or the bare SHA.

    The fork is fetched by URL, never through ``origin`` or a named remote;
    see ``_FORK_REF_NS`` for why.

    Raises ``click.BadParameter`` for a version that is not a plain ref name.
    """
    if not _FORK_VERSION_RE.fullmatch(target_version or '') or '..' in target_version:
        raise click.BadParameter(
            f'{target_version!r} is not a branch, tag or commit name that can be '
            'fetched from a fork (letters, digits, ".", "_", "-" and "/" only).',
            param_hint="'--version'",
        )
    m = re.match(r'^v?(\d+\.\d+\.\d+(?:-(?:rc|alpha|beta|preview)\d*)?)$', target_version)
    if m:
        tag = f'v{m.group(1)}'
        ref = f'{_FORK_REF_NS}/tags/{tag}'
        return tag, ref, f'+refs/tags/{tag}:{ref}'
    if _COMMIT_SHA_RE.match(target_version):
        sha = target_version.lower()
        return sha, sha, sha
    ref = f'{_FORK_REF_NS}/heads/{target_version}'
    return target_version, ref, f'+refs/heads/{target_version}:{ref}'


def default_box_version():
    """The ref `lager install` and `lager update` deploy when ``--version`` is
    not given: the release tag of the CLI doing the deploy.

    Both used to default to ``main``. That put every customer box on whatever
    had merged most recently, and `lager hello` flagged a freshly installed box
    as "not a release build" even when ``main`` happened to sit on the release
    commit. The CLI's own tag keeps the box and the CLI that drives it at the
    same release, needs no lookup to resolve, and has a pre-built image.

    ``main`` is still one ``--version main`` away. On an editable install the
    declared ``__version__`` is the last release even while the checkout is on
    a branch, so a bare deploy from a dev clone goes to that release, not to
    the branch -- the notice from `default_version_notice` says so.
    """
    from ... import __version__
    return f'v{__version__}'


def default_version_notice(target_version, newer=None):
    """The default a bare `--version` resolved to, and, when ``newer`` names a
    later release (see update_check.newer_release), how to get to it: the
    box follows the CLI, so the CLI is upgraded first."""
    notice = (f'No --version given: deploying {target_version}, the release '
              'that matches this CLI.')
    if newer:
        notice += (f'\nv{newer.lstrip("v")} is out: upgrade the CLI '
                   '(pip install --upgrade lager-cli), then run lager update.')
    return notice


def _fork_unreachable(stderr):
    """True when a fork fetch failed because the repository itself is not
    readable -- missing, private, or misspelled. GitHub answers all three the
    same way over anonymous HTTPS: "Repository not found", or an auth
    challenge that GIT_TERMINAL_PROMPT=0 turns into "could not read Username".
    """
    low = (stderr or '').lower()
    return any(s in low for s in (
        'repository not found',
        'could not read username',
        'terminal prompts disabled',
        'authentication failed',
    ))


def _fork_ref_missing(stderr):
    """True when the fork is readable but does not have the requested ref."""
    low = (stderr or '').lower()
    return any(s in low for s in (
        "couldn't find remote ref",
        'not our ref',
        'unadvertised object',
        'not found',
    ))


def _fetch_shell_script(fetch_ref, git_ref, source=None):
    """One round-trip: fetch, report fetch's own rc, then measure divergence.

    ``source`` is a fork's clone URL for ``--fork``; ``None`` fetches from
    ``origin`` exactly as before. A fork fetch passes ``--no-tags`` so git's
    tag auto-following cannot write the fork's tags into ``refs/tags/``, and
    no ``--filter``: the box is a ``blob:none`` partial clone whose only
    promisor is ``origin``, so a fork-only blob left behind here would later be
    lazily requested from lagerdata, which does not have it.

    ``--force`` is load-bearing, for the same reason the deploy script forces
    its ``--tags`` fetch. A box cloned before a tag was re-created upstream
    holds that tag at a different object, and an unforced fetch of
    ``refs/tags/<tag>:refs/tags/<tag>`` exits non-zero on it ("would clobber
    existing tag") — which stranded the box, because every later update failed
    the same way until someone force-fetched by hand. Origin's tag is the one
    that is right by definition here: the box checkout is a disposable mirror
    that this flow resets hard a few steps later.

    Forcing a branch fetch changes nothing — git already updates
    ``refs/remotes/origin/*`` forcibly through the default refspec.

    fetch's combined stdout+stderr precedes the ``LAGER_FETCH_RC=`` marker (so
    the caller's error classification still sees it); the rev-list line follows
    it.

    ``--left-right --count HEAD...<ref>`` returns a tab-separated ``<ahead>``
    and ``<behind>`` — commits on HEAD-not-in-target and on-target-not-in-HEAD
    respectively. Both directions are needed so a rollback
    (``--version <older>``) doesn't read as
    "already up to date" the way the older one-way ``HEAD..ref`` rev-list did:
    that variant only counted commits the box was *behind* and treated any
    "ahead" state as in-sync, making a downgrade impossible.
    """
    if source:
        # GIT_TERMINAL_PROMPT=0: a private or misspelled fork answers HTTPS
        # with an auth challenge, and git would otherwise sit waiting for a
        # username on a terminal nobody is watching.
        fetch_cmd = (
            'GIT_TERMINAL_PROMPT=0 git fetch --force --no-tags '
            f'{shlex.quote(source)} {shlex.quote(fetch_ref)}'
        )
    else:
        fetch_cmd = f'git fetch origin --force {fetch_ref}'
    return (
        f'cd ~/box && {fetch_cmd} 2>&1; '
        'echo "LAGER_FETCH_RC=$?"; '
        f'git rev-list --left-right --count HEAD...{git_ref} 2>/dev/null'
    )


# --- Pre-built box image (GHCR) --------------------------------------------
#
# `.github/workflows/box-image-publish.yml` builds box.Dockerfile on every v*
# tag and pushes it to ghcr.io/lagerdata/lager-box. `lager update` prefers
# pulling that image over building it on the box, which costs 6+ minutes cold.
#
# The premise is that a CI-built image is interchangeable with a box-built one:
# everything box-specific -- PicoScope, SEGGER, /etc/lager, customer binaries,
# the cargo/npm volumes -- is bind-mounted by start_box.sh at `docker run`
# time, never COPY'd into the image. So the same Dockerfile at the same tag
# produces an equivalent image wherever it is built.
#
# EVERY failure on this path is a miss that falls back to the local build:
# branch targets, unpublished tags, an unreachable registry, a wrong-arch
# manifest, a missing or mismatched provenance label. That bias is deliberate
# and load-bearing. The local build is slow but has always produced something
# that runs; the new failure mode a pull introduces is a box that comes up
# FAST AND BROKEN, which on a customer box is strictly worse than slow. Never
# trade the second for the first.

_BOX_IMAGE_REGISTRY = 'ghcr.io/lagerdata/lager-box'
_GHCR_HOST = 'https://ghcr.io'

# The OCI label the publisher stamps with the tag it built, and the only
# evidence a pulled image offers about what is inside it.
_IMAGE_VERSION_LABEL = 'org.opencontainers.image.version'

# Manifest types to accept when resolving a digest. Sending the wrong Accept
# can make a registry hand back a CONVERTED manifest, whose digest is not the
# one docker will resolve on the box -- the pull would then miss on a digest
# we ourselves just published.
_MANIFEST_ACCEPT = (
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.v2+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
)

# Registry probes must fail FAST. They run before the container is stopped and
# they double as the reachability test deciding whether to attempt a pull at
# all. On a restricted network where ghcr.io black-holes (DROP rather than
# REJECT), a generous timeout would be paid on EVERY update before falling
# back -- turning a speedup into a multi-minute regression at exactly the
# sites least able to absorb one.
_REGISTRY_TIMEOUT = (3, 5)  # (connect, read) seconds

# Ceiling on the on-box `docker pull`. The image is ~1 GB, so this is generous
# for a healthy link while staying bounded: resolving the digest proves
# ghcr.io is reachable from the OPERATOR's machine, not from the box, and a
# box on a different egress path can still stall.
_PULL_TIMEOUT_S = 300

_BoxImageResult = collections.namedtuple(
    '_BoxImageResult', ('ok', 'digest', 'reason'),
)


def _box_image_pull_enabled(flag, env=None):
    """Whether a GHCR pull may be attempted at all.

    ON by default. A pulled update skips the 10-20 minute on-box build, and
    leaves no build cache behind to fill the disk. ``LAGER_BOX_IMAGE_PULL``
    reads exactly as `lager install` reads it: unset leaves the default on,
    1/true/yes (any case) turn it on, and any other value turns it off.
    ``--pull`` forces it on for one run; ``--no-pull`` (handled by the
    caller) is the switch that routes the fleet around a bad published image
    without shipping a CLI release.
    """
    if flag:
        return True
    env = os.environ if env is None else env
    value = env.get('LAGER_BOX_IMAGE_PULL')
    if value is None or not value.strip():
        return True
    return value.strip().lower() in ('1', 'true', 'yes')


def _box_image_ref_for_version(target_version):
    """Return the GHCR image ref for a release tag, or ``None``.

    Only release tags are published, so ``main``, feature branches and
    anything else return ``None`` and the caller builds locally. The accepted
    shapes mirror ``resolve_version_ref`` above -- and the identical regex in
    ``cli/deployment/scripts/setup_and_deploy_box.sh`` -- so "what has an
    image" cannot drift from "what has a tag".
    """
    if not target_version:
        return None
    m = re.match(
        r'^v?(\d+\.\d+\.\d+(?:-(?:rc|alpha|beta|preview)\d*)?)$',
        target_version,
    )
    if not m:
        return None
    return f'{_BOX_IMAGE_REGISTRY}:v{m.group(1)}'


def _resolve_image_digest(image_ref, *, http=requests):
    """Resolve a GHCR tag reference to an immutable ``sha256:`` digest.

    Returns ``(digest, reason)``; ``digest`` is ``None`` on every failure and
    ``reason`` is a short string for the verbose log.

    Pulling by digest rather than by tag is what makes the deploy
    reproducible. A tag is mutable: between deciding to pull and pulling it
    can move, so two boxes updated to "the same version" minutes apart can
    legitimately end up running different bytes, with nothing on either box
    recording which. Resolving once here and pulling that digest closes the
    window and gives us something worth writing to /etc/lager/image-source.

    Uses the ANONYMOUS token flow on purpose. The package is public, and
    authenticating with the operator's own credentials would make a package
    that boxes cannot read appear to work perfectly in testing.

    ``http`` is injected so tests drive this without patching requests
    globally.
    """
    repo, _, tag = image_ref.rpartition(':')
    repo_path = repo.split('/', 1)[1] if '/' in repo else repo
    try:
        tok = http.get(
            f'{_GHCR_HOST}/token',
            params={'scope': f'repository:{repo_path}:pull', 'service': 'ghcr.io'},
            timeout=_REGISTRY_TIMEOUT,
        )
        if tok.status_code != 200:
            return None, f'token request returned {tok.status_code}'
        token = (tok.json() or {}).get('token')
        if not token:
            return None, 'token request returned no token'
        resp = http.head(
            f'{_GHCR_HOST}/v2/{repo_path}/manifests/{tag}',
            headers={
                'Authorization': f'Bearer {token}',
                'Accept': ', '.join(_MANIFEST_ACCEPT),
            },
            timeout=_REGISTRY_TIMEOUT,
        )
    except requests.exceptions.RequestException as exc:
        return None, f'registry unreachable ({type(exc).__name__})'
    except ValueError:
        return None, 'token response was not JSON'
    if resp.status_code == 404:
        return None, 'not published'
    if resp.status_code != 200:
        return None, f'manifest request returned {resp.status_code}'
    digest = (resp.headers or {}).get('Docker-Content-Digest', '')
    if not digest.startswith('sha256:'):
        return None, 'registry returned no content digest'
    return digest, 'ok'


_DIGEST_RE = re.compile(r'^sha256:[0-9a-f]{64}$')


def _resolve_image_digest_on_box_cmd(image_ref):
    """Shell command that resolves ``image_ref`` to its digest FROM THE BOX.

    The fallback for an operator machine that cannot reach ghcr.io when the box
    can. Seen on a client network whose office traffic is TLS-inspected: the
    laptop's `requests` (certifi's bundle, not the OS store) failed with an
    SSLError while every box reached ghcr.io directly. The box is the machine
    that has to pull, so asking it tests the right network anyway. Same
    anonymous token flow and Accept list as ``_resolve_image_digest``; prints
    the digest, or nothing.
    """
    repo, _, tag = image_ref.rpartition(':')
    repo_path = repo.split('/', 1)[1] if '/' in repo else repo
    accept = ', '.join(_MANIFEST_ACCEPT)
    return (
        'command -v curl >/dev/null 2>&1 || exit 0; '
        f"T=$(curl -fsS --max-time 8 'https://ghcr.io/token?scope=repository:{repo_path}:pull&service=ghcr.io' "
        r"""2>/dev/null | sed -n 's/.*"token" *: *"\([^"]*\)".*/\1/p'); """
        '[ -n "$T" ] || exit 0; '
        f'curl -fsSI --max-time 8 -H "Authorization: Bearer $T" -H \'Accept: {accept}\' '
        f"'https://ghcr.io/v2/{repo_path}/manifests/{tag}' 2>/dev/null "
        r"""| tr -d '\r' | sed -n 's/^[Dd]ocker-[Cc]ontent-[Dd]igest: *//p'"""
    )


def _resolve_image_digest_on_box(ssh_runner, image_ref):
    """``(digest, reason)`` like ``_resolve_image_digest``, asked of the box."""
    try:
        res = ssh_runner(_resolve_image_digest_on_box_cmd(image_ref), timeout_secs=30)
    except (subprocess.SubprocessError, OSError) as exc:
        return None, f'box could not be asked ({type(exc).__name__})'
    digest = (res.stdout or '').strip().splitlines()[-1:] or ['']
    if _DIGEST_RE.match(digest[0]):
        return digest[0], 'ok'
    return None, 'the box could not resolve it either'


def _digest_ref(image_ref, digest):
    """``repo:tag`` + digest -> the immutable ``repo@sha256:...`` reference."""
    return f'{image_ref.rpartition(":")[0]}@{digest}'


def _docker_pull_cmd(image_ref, digest):
    """Shell snippet: pull the image by digest, for THIS box's architecture.

    The published manifest is single-platform amd64 and is NOT a multi-arch
    index, so there is nothing for docker to negotiate against: without an
    explicit --platform, a non-amd64 host pulls the amd64 image anyway, tags it
    `lager`, and start_box.sh then dies with `exec format error`.

    This is defence in depth, not support for another architecture. A box is
    documented as x86-64 only (docs/source/getting-started/overview.mdx), and
    box.Dockerfile could not build anywhere else regardless -- the LabJack
    installers below are fetched from hardcoded x64 URLs with no arch
    branch. So the guard does not rescue a working arm box; it makes an
    unsupported host fail the way it always did (cleanly, at the build) instead
    of newly failing at container start with a confusing exec error. Cheap
    insurance against a wrong-arch tag from any source.

    `dpkg --print-architecture` stays unquoted so the box's shell expands it.

    Pulls through a THROWAWAY, empty docker config so the request goes out
    anonymously. The image is public, and inheriting the box's ambient
    credentials makes the pull depend on state that has nothing to do with
    this feature: a box that ever logged in to ghcr.io for something else
    sends those credentials, GHCR evaluates them against *this* repository
    rather than falling back to anonymous, and returns `denied: denied` for a
    package anyone can read. Observed exactly that on a workstation with
    credentials for a different ghcr.io org. The update still recovers -- the
    denial is classified and falls back to a build -- but the feature would
    silently stop helping that box for a reason unrelated to the image.

    Safe on a box because nothing here uses a docker *context*; the box talks
    to the default local socket, the same way start_box.sh's plain
    `docker build` does. The directory is removed even when the pull fails,
    and the pull's exit status is preserved for the caller to classify.
    """
    platform = 'linux/$(dpkg --print-architecture 2>/dev/null || uname -m)'
    return (
        'cfg=$(mktemp -d) || exit 1; '
        f'docker --config "$cfg" pull --platform "{platform}" '
        f'{shlex.quote(_digest_ref(image_ref, digest))}; '
        'rc=$?; rm -rf "$cfg"; exit $rc'
    )


def _docker_inspect_label_cmd(ref, label=_IMAGE_VERSION_LABEL):
    """Shell snippet printing one label of a local image, or empty."""
    fmt = '{{index .Config.Labels "' + label + '"}}'
    return (
        f'docker image inspect --format {shlex.quote(fmt)} '
        f'{shlex.quote(ref)} 2>/dev/null'
    )


def _docker_tag_cmd(ref, local_tag='lager'):
    """Shell snippet: point the local ``lager`` tag at a pulled image."""
    return f'docker tag {shlex.quote(ref)} {shlex.quote(local_tag)}'


def _docker_untag_cmd(ref):
    """Shell snippet: drop a reference without touching the underlying image.

    Best-effort by construction. After the pulled image is tagged `lager` its
    digest reference is redundant, and leaving it attached is what would stop
    the existing `docker image prune -f` from ever reclaiming the image: prune
    removes only images with no references left, so a lingering digest ref
    keeps every superseded ~1 GB image on disk forever.
    """
    return f'docker rmi {shlex.quote(ref)} >/dev/null 2>&1 || true'


def _pull_failure_reason(result):
    """Classify a failed `docker pull` into a short, actionable reason.

    The build-failure hints further down are all docker-BUILD specific, so a
    pull failing on auth, an absent manifest, or a full disk would otherwise
    report nothing anyone can act on.
    """
    err = ((result.stderr or '') + (result.stdout or '')).lower()
    if 'no space left' in err:
        return 'no space left on the box'
    if 'unauthorized' in err or 'authentication required' in err or 'denied' in err:
        return 'registry denied access (is the package still public?)'
    if ('does not match the specified platform' in err
            or 'no matching manifest' in err):
        return "no image published for this box's architecture"
    if 'manifest unknown' in err or 'not found' in err:
        return 'not published'
    if ('timeout' in err or 'temporary failure' in err
            or 'no such host' in err or 'dial tcp' in err
            or 'connection refused' in err):
        return 'box cannot reach the registry'
    return 'pull failed'


def _pull_miss_is_actionable(reason):
    """True when a pull miss is worth reporting outside --verbose.

    Most misses are benign and self-correcting: the tag has no image, or this
    box cannot reach ghcr.io. The update falls back and works, and shouting
    about it on every restricted-network box would train people to ignore the
    message.

    These four are different -- each means the feature is silently disabled by
    something a person has to go fix (package flipped private, publish
    workflow broken or not yet run for this tag, an image published under a
    tag it was not built from). Left quiet, the fleet would just go on
    building locally and nobody would know why.
    """
    return any(s in reason for s in (
        'denied access',
        'no version label',
        'claims',
        'no content digest',
    ))


def _acquire_box_image(ssh_runner, *, image_ref, digest, expect_version,
                       pull_timeout_s=_PULL_TIMEOUT_S):
    """Pull a published box image onto the box and verify it is what it claims.

    Deliberately does NOT tag it as `lager`: the caller does that only after
    the containers are stopped, so every failure here leaves a running box
    completely untouched.

    Returns a ``_BoxImageResult``. ``ok`` False always means "fall back to the
    local build", never "fail the update".

    The verification is the reason this function exists. A local build is
    provably made from the tree the box just checked out and hashed; a pulled
    image carries no such proof, and Step 12 only ever confirms that *a*
    container is running -- it would report success on a box serving the wrong
    version entirely. So the image has to claim, in a label the publisher
    stamps from the tag it actually built, to be the version we asked for.

    An image carrying NO version label is rejected too. Images published
    before the labelling workflow landed are indistinguishable from an image
    built from anything at all, and "no evidence" is not "good evidence".
    """
    ref = _digest_ref(image_ref, digest)

    def _discard():
        # A rejected image is ~1 GB; do not leave it parked on the box.
        try:
            ssh_runner(_docker_untag_cmd(ref), timeout_secs=60)
        except (subprocess.SubprocessError, OSError):
            pass

    try:
        pull = ssh_runner(_docker_pull_cmd(image_ref, digest),
                          timeout_secs=pull_timeout_s)
    except subprocess.TimeoutExpired:
        # subprocess.run RAISES rather than returning on timeout, so this is
        # the black-holed-registry path, not an error case.
        return _BoxImageResult(False, None, f'pull exceeded {pull_timeout_s}s')
    except (subprocess.SubprocessError, OSError) as exc:
        return _BoxImageResult(False, None, f'pull failed ({type(exc).__name__})')
    if pull.returncode != 0:
        return _BoxImageResult(False, None, _pull_failure_reason(pull))

    try:
        got = ssh_runner(_docker_inspect_label_cmd(ref), timeout_secs=60)
    except (subprocess.SubprocessError, OSError) as exc:
        _discard()
        return _BoxImageResult(
            False, None, f'could not inspect pulled image ({type(exc).__name__})')
    # A Go template indexing a missing key prints the literal `<no value>`.
    label = (got.stdout or '').strip() if got.returncode == 0 else ''
    if label in ('', '<no value>'):
        _discard()
        return _BoxImageResult(False, None, 'image carries no version label')
    if label != expect_version:
        _discard()
        return _BoxImageResult(
            False, None, f'image claims {label}, expected {expect_version}')
    return _BoxImageResult(True, digest, 'ok')


def wait_for_box_ready(box_ip, *, timeout_s=60, initial_delay_s=2):
    """Poll the box health endpoints until both services answer or timeout.

    Returns True on ready, False on timeout. Requires both:
      - :9000/health — box_http_server, the primary HTTP API the CLI uses
      - :5000/health — lager.python.service, still used by `lager python`
        and historically the last service to come up after a restart
    so a successful update means the whole box is usable, not just one port.
    """
    deadline = time.monotonic() + timeout_s
    time.sleep(initial_delay_s)
    backoff = 1.0
    pending = {9000, 5000}
    while time.monotonic() < deadline:
        for port in sorted(pending):
            try:
                from ...gateway_auth import auth_headers_for_box
                from ...box_storage import check_gateway_status
                r = requests.get(f'http://{box_ip}:{port}/health', timeout=3,
                                 headers=auth_headers_for_box(box_ip))
                # Non-raising gateway check: first contact with a gated box
                # records the mapping and retries with the stored token so a
                # healthy gated box reads as ready. A denial reads as
                # not-ready and falls to the timeout path rather than
                # aborting the update's readiness poll.
                r, _gate_verdict = check_gateway_status(r, box_ip)
                if r.status_code == 200:
                    pending.discard(port)
            except requests.exceptions.RequestException:
                pass
        if not pending:
            return True
        time.sleep(backoff)
        backoff = min(backoff * 1.5, 5.0)
    return False


# Files whose contents are secret and whose owner therefore matters as much as
# their mode. Mode 0600 grants the OWNER alone, so tightening one of these under
# the wrong owner locks the runtime out of it entirely.
#
# mcp_token is the MCP server's optional bearer token. The box writes it as the
# container user, so it needs no repair in the normal course; it is here for
# the copy restored from a backup or placed by hand, where a wrong owner makes
# the server refuse every request. box/start_box.sh carries the same list, and
# box/lager/constants.py is where the box side names the path.
_SECRET_FILES = (
    '/etc/lager/org_secrets.json',
    '/etc/lager/secret_key',
    '/etc/lager/mcp_token',
)

# uid 33 is www-data, the user the container runs as. Hardcoded because it is
# baked into the container image, not discovered at runtime.
_CONTAINER_UID = 33


def _secret_ownership_shell_cmd(files=_SECRET_FILES, uid=_CONTAINER_UID):
    """Shell snippet that gives the secret files back to the container user.

    A secrets file copied onto a box by hand belongs to whoever copied it. The
    boot script then tightens it to 0600 — successfully, because that same user
    owns it — and uid 33 can no longer read its own secrets. Nothing fails
    loudly: secret injection just returns empty and scripts break far from the
    cause.

    Best-effort by construction. `sudo -n` so a box whose sudoers predates the
    chown grant fails instantly instead of blocking on a password prompt no one
    is there to answer, and every branch swallows its failure — an unreadable
    secrets file must never be the reason an update fails. Boxes that miss the
    repair still get the boot-time warning telling them what to run by hand.

    No chmod: after the chown this user no longer owns the file, and the
    container tightens the mode itself on the next load.
    """
    quoted = ' '.join(shlex.quote(f) for f in files)
    return (
        f'for f in {quoted}; do '
        f'if [ -f "$f" ]; then sudo -n /bin/chown {uid}:{uid} "$f" 2>/dev/null || true; fi; '
        'done; true'
    )


def _flatten_shell_cmd():
    """Shell snippet that flattens the sparse-checkout layout (`box/` -> root).

    Each top-level name that `box/` provides is *removed* from the root and
    then moved into place, rather than copied over the top of whatever is
    already there. The old `cp -rf box/* .` was additive: it overwrote changed
    files but never removed ones the new tree no longer contained, so a file
    deleted upstream persisted on every box indefinitely and was baked into
    the runtime image by the next docker build. Boxes were found carrying
    modules deleted thirteen minor versions earlier, including the
    execute-capable MCP tools removed as a deliberate security reduction.
    Because `rm -rf box` then deleted the tracked source, the flattened tree
    was untracked and `git checkout -f` / `git reset --hard` had no authority
    over it — nothing else in the update path could ever clean it up.

    Invariants:

    - **`nullglob` is load-bearing.** Without it an unmatched `box/*` stays
      the literal string and `$name` becomes `*`. Every expansion here is
      also quoted, so even then `rm` would target a file literally named
      `*` rather than globbing, but the two guards together make an empty
      `box/` a no-op instead of an error.
    - **Removing before the move is what makes deletions propagate**, and it
      also stops `mv` from nesting `box/lager` *inside* an existing `lager/`
      (the classic `mv a b` behavior when `b` is a directory).
    - **Only the names `box/` provides are touched.** A blanket wipe of `~/box`
      would take out `.git` and the root-level tracked files — root and `box/`
      both carry a `README.md` (see `_pull_shell_script`). `box/` ships no
      `cli` or `.git` entry, so the sparse-checked-out `~/box/cli` the host
      CLI install needs is never in range.
    - **`rmdir`, not `rm -rf`, retires the source directory.** It only
      succeeds once every entry has moved, so a partial flatten leaves `box/`
      intact and the next run recovers. `rm -rf box` here would destroy the
      source that a retry depends on.

    `mv` rather than `cp` because both sides are the same filesystem, making
    each entry an atomic rename: no disk doubling, and no window where a
    half-copied tree looks complete.

    Deletion of a whole top-level name is still not propagated — if `box/foo`
    disappeared upstream, `~/box/foo` would remain, since the loop only walks
    what `box/` currently provides. Every file the runtime image is built from
    lives under the single name `lager`, which is removed and recreated
    wholesale, so this does not affect the build context.
    """
    return (
        'cd ~/box && '
        '{ if [ -d box ]; then '
        'shopt -s dotglob nullglob; '
        'for src in box/*; do '
        'name=${src#box/}; '
        'rm -rf "./$name"; '
        'mv "$src" "./$name"; '
        'done; '
        'rmdir box 2>/dev/null; '
        'fi; true; }'
    )


# Files whose contents legitimately invalidate the cached Docker image.
# Dockerfile is the universal one; requirements.txt may not exist on every box
# revision, so we sha256sum it only when present.
#
# Working-tree paths (post-flatten layout on the box) vs git blob paths (repo
# keeps the `box/` prefix). Target-ref hashing uses the git paths so --check
# can compare the upcoming pull's build inputs to /etc/lager/build-hash without
# checking it out. Individual blobs are listed separately from the source tree
# because `_build_hash_shell_cmd` hashes `_BUILD_HASH_INPUTS` first and then
# walks `_BUILD_HASH_SOURCE_DIRS` — Dockerfile/requirements therefore appear
# twice in the aggregate, and the at-ref hasher must match that composition.
_BUILD_HASH_INPUTS = [
    '~/box/lager/docker/box.Dockerfile',
    '~/box/lager/requirements.txt',
]
_BUILD_HASH_GIT_BLOBS = [
    # (git path under ~/box, absolute working-tree path after flatten)
    ('box/lager/docker/box.Dockerfile', '~/box/lager/docker/box.Dockerfile'),
    ('box/lager/requirements.txt', '~/box/lager/requirements.txt'),
]

# Source trees whose contents also invalidate the cached image. The Dockerfile
# `COPY`s these into the image, so a pure-Python change must wipe it: without
# them in the hash, `must_wipe_image` stays false for every source-only change
# and correctness rests entirely on BuildKit's COPY cache. That held only by
# luck — an early `COPY *.py` layer tended to change too, invalidating the
# later layers — and it is exactly the kind of silent staleness that let
# deleted files survive in the runtime image.
_BUILD_HASH_SOURCE_DIRS = [
    '~/box/lager',
]
# Git-tree prefix corresponding to `_BUILD_HASH_SOURCE_DIRS` after flatten
# (`box/lager/...` blob → `$HOME/box/lager/...` working-tree path).
_BUILD_HASH_GIT_SOURCE_PREFIX = 'box/lager'

# --- Oscilloscope daemon ---------------------------------------------------
#
# The daemon is a Rust binary, and it is deliberately NOT part of the build
# hash above. box.Dockerfile does not COPY it: `start_box.sh` bind-mounts it
# from the host over `/usr/local/bin/oscilloscope-daemon`, so a Rust change
# does not invalidate the image and must not wipe it. Folding it into
# `_BUILD_HASH_SOURCE_DIRS` would throw away the whole ~1 GB image and its
# layer cache to reinstall a 4 MB binary the image never contained.
#
# It gets its own hash and its own decision instead, so a Rust change
# rebuilds the daemon (a cargo build, warm) and a Python change does not.
#
# The build itself is start_box.sh's job, because that is the one path
# `lager install`, `lager update`, `box config apply` and a manual restart
# all share -- doing it here meant a freshly provisioned box had no daemon
# until someone ran an update. What this file decides is only whether the
# daemon is stale, so the "already up to date" early exit cannot skip
# start_box.sh and strand it. The digest below is therefore computed in two
# places (here and box/oscilloscope_daemon.sh, which start_box.sh sources);
# `test_update_scope_daemon.py` runs both over one tree and requires them to
# agree, because silent drift would mean update always forces the rebuild
# path and start_box.sh always declines to build.
#
# The one thing this file does beyond deciding: on a pulled update it RUNS
# that same script, before the box stops, against the pulled image (see
# `_daemon_prebuild_cmd`). It calls the box's copy rather than carrying a
# copy of the build, so there is still exactly one implementation.
_DAEMON_SOURCE_DIR = '~/box/oscilloscope-daemon'
# The script that builds it, relative to ~/box. start_box.sh sources it.
_DAEMON_SCRIPT = 'oscilloscope_daemon.sh'
# Its exit statuses when run on its own.
_DAEMON_SCRIPT_FAILED = 1
_DAEMON_SCRIPT_SKIPPED = 2
# Where the box records the hash of the sources its binary was built from.
# start_box.sh writes it; this reads it to decide whether the daemon is
# stale. It sits beside the binary rather than in /etc/lager because the
# box user owns that directory unconditionally.
_DAEMON_HASH_FILE = '~/third_party/oscilloscope-daemon.hash'
# Cargo registry and target volumes used by start_box.sh's build. Named
# here only so `--force` can wipe them for a genuinely cold rebuild.
_DAEMON_VOLUMES = ('lager-daemon-cargo', 'lager-daemon-target')
# The PicoTech headers the daemon's build.rs generates its bindings from.
# PicoTech's licence keeps them out of the repo. build.rs builds each
# PicoScope family whose headers are installed and leaves the others out, so
# any one family is enough; with none the build can only fail -- and,
# recording no hash, fail again on every update. Keep these identical to
# `picotech_headers_present` and `oscilloscope_source_hash` in
# box/oscilloscope_daemon.sh;
# `test_update_scope_daemon.py` runs both and compares.
_DAEMON_SDK_INCLUDE = '/opt/picoscope/include'
# One of these is enough for build.rs to build a family.
_DAEMON_SDK_HEADERS = (
    'libps2000/ps2000.h',
    'libps2000a/ps2000aApi.h',
    'libps4000a/ps4000aApi.h',
    'libps5000a/ps5000aApi.h',
)
# ps3000a is enough too, but only beside a PicoConnectProbes.h: its headers
# include that, and PicoTech ships it with other families.
_DAEMON_SDK_PS3000A_HEADER = 'libps3000a/ps3000aApi.h'
_DAEMON_SDK_PROBES_HEADERS = tuple(
    f'{family}/PicoConnectProbes.h' for family in (
        'libps3000a', 'libps4000a', 'libps5000a', 'libps6000a', 'libpsospa'))
# Every directory build.rs reads headers from: each family's own, plus
# libps6000a and libpsospa for the headers families share.
_DAEMON_SDK_DIRS = (
    'libps2000', 'libps2000a', 'libps3000a', 'libps4000a', 'libps5000a',
    'libps6000a', 'libpsospa',
)


def _daemon_hash_shell_cmd(include=_DAEMON_SDK_INCLUDE):
    """Shell snippet that prints a hash of the daemon's build inputs: its
    Rust sources and the PicoTech headers they are built against.

    Same shape and the same guarantees as `_build_hash_shell_cmd` — sorted
    walk so the value is stable across boxes, paths included in each
    `sha256sum` line so renames and deletions register, empty output when the
    tree is absent (a box whose sparse checkout predates the daemon).

    `target/` is excluded because it is build output: hashing it would make
    the value change as a *result* of building, so every run would see a
    mismatch and rebuild forever. Nothing else under the tree is derived.

    The headers are in it because build.rs builds whichever PicoScope
    families have theirs installed. Without them, a box that gained a
    family's SDK would keep a daemon built without it until the Rust next
    changed.
    """
    sdk_dirs = ' '.join(f'{include}/{d}' for d in _DAEMON_SDK_DIRS)
    return (
        'out=$('
        '[ -d ' + _DAEMON_SOURCE_DIR + ' ] && { '
        'find ' + _DAEMON_SOURCE_DIR + ' -type f '
        "-not -path '*/target/*' -not -path '*/.git/*' -print0; "
        'for d in ' + sdk_dirs + '; do '
        'if [ -d "$d" ]; then find "$d" -type f -print0; fi; '
        'done; '
        '} | sort -z | xargs -0 -r sha256sum'
        '); '
        '[ -n "$out" ] && echo "$out" | sha256sum | cut -d" " -f1'
    )


def _daemon_headers_shell_cmd(include=_DAEMON_SDK_INCLUDE):
    """Shell snippet that prints 1 when the headers of at least one family
    the daemon can be built with are installed, and 0 when none are."""
    alone = ' || '.join(
        f'[ -f {include}/{header} ]' for header in _DAEMON_SDK_HEADERS)
    probes = ' || '.join(
        f'[ -f {include}/{header} ]' for header in _DAEMON_SDK_PROBES_HEADERS)
    ps3000a = f'{{ [ -f {include}/{_DAEMON_SDK_PS3000A_HEADER} ] && {{ {probes}; }}; }}'
    return f'if {alone} || {ps3000a}; then echo 1; else echo 0; fi'


# PicoTech's USB vendor id, as sysfs spells it.
_PICOTECH_USB_VENDOR = '0ce9'
_USB_SYSFS_DEVICES = '/sys/bus/usb/devices'
# What `lager install` puts on a box, from PicoTech's apt repo; each ships its
# family's headers under /opt/picoscope/include. Keep identical to Step 4.5 of
# setup_and_deploy_box.sh and to oscilloscope_daemon.sh.
_PICOTECH_APT_REPO = 'https://labs.picotech.com/picoscope7/debian/'
_PICOTECH_APT_PACKAGES = (
    'libps2000', 'libps2000a', 'libps3000a', 'libps4000a', 'libps5000a',
    'libps6000a', 'libpsospa',
)
# Product ids whose family is certain. The daemon identifies a model by asking
# the driver, not from the id, so this maps only what has been seen on
# hardware; any other id gets the whole set. Keep identical to
# `picotech_packages_needed` in oscilloscope_daemon.sh.
_PICOTECH_PRODUCT_PACKAGES = {
    '1007': 'libps2000',
}


def _pico_products_shell_cmd(sysfs=_USB_SYSFS_DEVICES):
    """Shell snippet that prints the USB product ids of the attached PicoTech
    devices, sorted and space-separated; nothing when there are none.

    Reads sysfs because the box host need not have usbutils. Keep identical to
    `picotech_products` in oscilloscope_daemon.sh; a test runs both and
    compares.
    """
    return (
        f'for d in {sysfs}/*; do '
        f'[ "$(cat "$d/idVendor" 2>/dev/null)" = {_PICOTECH_USB_VENDOR} ] '
        '|| continue; '
        'cat "$d/idProduct" 2>/dev/null || true; '
        "done | sort -u | tr '\\n' ' ' | sed 's/ $//'"
    )


def _picotech_packages_needed(products):
    """The packages to install for these product ids, in the same order
    `picotech_packages_needed` in oscilloscope_daemon.sh prints them."""
    needed = []
    for pid in sorted(set(products)):
        package = _PICOTECH_PRODUCT_PACKAGES.get(pid)
        if package is None:
            return list(_PICOTECH_APT_PACKAGES)
        needed.append(package)
    return needed


def _scope_sdk_warning(facts):
    """Operator-facing text when a PicoScope is attached but no family's
    headers are installed, so the daemon cannot be built; None otherwise.

    Both facts must be an explicit answer. Most boxes have no PicoScope, and a
    probe that predates either fact says nothing about this box.
    """
    if facts.get('DAEMON_SDK_HEADERS') != '0':
        return None
    products = facts.get('DAEMON_PICO_PRODUCTS', '').split()
    if not products:
        return None
    packages = ' '.join(_picotech_packages_needed(products))
    return (
        'A PicoScope is attached but the scope daemon is unavailable: no '
        f'PicoTech SDK headers in {_DAEMON_SDK_INCLUDE}. '
        f'Run `lager update` without --skip-picoscope to install the SDK, or '
        f'install {packages} from {_PICOTECH_APT_REPO} on the box with '
        f'`sudo apt-get install {packages}` once that repo is added; then '
        '`lager update` builds the daemon.'
    )


# PicoTech's apt repo as `lager install` adds it. The key and the list are
# staged in /tmp and copied into place with the cp/chmod/rm commands that
# install's /etc/sudoers.d/lagerdata-udev grants by name (since v0.55.0), so
# keep these identical to the PicoTech SDK step of setup_and_deploy_box.sh;
# `test_update_scope_daemon.py` compares them.
_PICOTECH_KEY_URL = 'https://labs.picotech.com/Release.gpg.key'
_PICOTECH_KEYRING = '/usr/share/keyrings/picotech-archive-keyring.gpg'
_PICOTECH_SOURCES_LIST = '/etc/apt/sources.list.d/picoscope7.list'
_PICOTECH_SOURCES_LINE = (
    f'deb [signed-by={_PICOTECH_KEYRING}] {_PICOTECH_APT_REPO} picoscope main')


def _picotech_sdk_wanted(facts, *, skip_picoscope):
    """Whether this update installs the PicoTech SDK: on every box with no
    family's headers, as `lager install` does, unless --skip-picoscope.

    Deliberately not conditional on a PicoScope being attached, for the reason
    `_daemon_needs_build` gives: a scope has to work the moment it is plugged
    in. An older probe that did not answer is unknown, not missing.
    """
    return not skip_picoscope and facts.get('DAEMON_SDK_HEADERS') == '0'


def _picotech_repo_setup_cmd():
    """Shell snippet that adds PicoTech's apt repo the way `lager install`
    does. It runs in update's one sudo session: on a box installed with
    v0.55.0 or later every sudo below matches a NOPASSWD grant, and an older
    box asks for its password there, once, with the other privileged steps.

    gnupg and wget are installed first, as install does; on the stock Ubuntu
    a box runs that is a no-op. `sudo VAR=value apt-get` rather than
    `sudo env ...` so it matches the box-config `SETENV: /usr/bin/apt-get`
    grant.
    """
    key_tmp = '/tmp/picotech-archive-keyring.gpg'
    list_tmp = '/tmp/picoscope7.list'
    return ' && '.join((
        'sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get '
        'install -y -qq --no-install-recommends gnupg wget >/dev/null',
        f'wget -qO- {_PICOTECH_KEY_URL} | gpg --dearmor > {key_tmp}',
        f'sudo /bin/cp {key_tmp} {_PICOTECH_KEYRING}',
        f'sudo /bin/chmod 644 {_PICOTECH_KEYRING}',
        f'sudo /bin/rm -f {key_tmp}',
        f"printf '%s\\n' {shlex.quote(_PICOTECH_SOURCES_LINE)} > {list_tmp}",
        f'sudo /bin/cp {list_tmp} {_PICOTECH_SOURCES_LIST}',
        f'sudo /bin/chmod 644 {_PICOTECH_SOURCES_LIST}',
        f'sudo /bin/rm -f {list_tmp}',
    ))


def _picotech_sdk_step(ssh_host, username, ssh_runner, *, repo_ready):
    """Step 7d: install the PicoTech SDK once its apt repo is in place.

    Returns (status, color, warning-or-None). Never raises and never fails
    the update, like Step 7c: the box comes up either way, with a daemon that
    drives Rigol scopes only, and a failure prints what to run on the box.
    The install rides the box-config `SETENV: /usr/bin/apt-get` grant over
    BatchMode, so it never prompts.
    """
    packages = list(_PICOTECH_APT_PACKAGES)
    if not repo_ready:
        return 'FAILED', 'yellow', (
            f'Warning: could not add the PicoTech apt repo ({_PICOTECH_APT_REPO}), '
            'so the PicoTech SDK is not installed and the scope daemon cannot '
            f'drive a PicoScope. Check that {ssh_host} can reach '
            'labs.picotech.com and run `lager update` again, or pass '
            '--skip-picoscope to stop trying.')
    res = apt_install(ssh_host, packages, ssh_runner=ssh_runner, user=username)
    if res.ok:
        return f'OK (installed {" ".join(packages)})', 'green', None
    reason = (res.message or '').strip().splitlines()[0] if res.message else 'unknown error'
    return 'FAILED', 'yellow', (
        f'Warning: could not install the PicoTech SDK ({reason}). The scope '
        f'daemon cannot drive a PicoScope without it. On the box ({ssh_host}) '
        f'run: {res.manual_fix}')


def _read_sdk_headers(ssh_runner):
    """Re-run the probe's headers check: '1', '0', or '' when it did not
    answer. Step 7d installs headers after the probe ran."""
    r = ssh_runner(_daemon_headers_shell_cmd())
    return r.stdout.strip() if r.returncode == 0 else ''


def _daemon_needs_build(facts, *, force):
    """Whether the box's daemon binary is stale relative to its Rust sources
    and the PicoTech headers it was built against.

    Returns ``(stale: bool, reason: str)``; ``reason`` is for the operator,
    and is why-not when ``stale`` is False.

    This does not build anything -- start_box.sh does, because it is the one
    path `lager install`, `lager update`, `box config apply` and a manual
    restart all share. What this decides is narrower: whether `lager update`
    is allowed to take its "already up to date" early exit, which would skip
    start_box.sh entirely and leave a stale daemon in place indefinitely.

    Deliberately not conditional on a PicoScope being attached. A scope has
    to work the moment it is plugged in, and that cannot be true if the
    daemon is only built on boxes that already had one.
    """
    if not facts.get('DAEMON_SOURCE_HASH'):
        return False, 'no daemon sources on the box'
    # Not conditional on the PicoTech headers either: without them the
    # daemon is built to drive Rigol scopes only.
    if force:
        return True, '--force'
    if facts.get('DAEMON_BINARY') != '1':
        return True, 'no daemon built yet'

    stored = facts.get('DAEMON_HASH_STORED', '')
    if not stored:
        # A binary with no recorded hash was put there by hand --
        # `build_daemon.sh` + `scp` was the only way to install one before
        # this existed. Rebuild once so the recorded hash describes a binary
        # something actually vouches for.
        return True, 'daemon was installed by hand'
    if stored != facts['DAEMON_SOURCE_HASH']:
        return True, 'Rust sources or PicoTech headers changed'
    return False, 'daemon up to date'



def _daemon_prebuild_cmd(image):
    """Shell snippet: build the daemon from `image` while the box still serves.

    For a pulled update whose daemon is stale. Without it the build happened
    inside start_box.sh, after Step 8 had stopped the container -- 22 s of a
    39 s outage on one measured update. Run first, it records the hash, and
    start_box.sh then finds the daemon current and does not build.

    `image` is the pulled digest reference, because the binary has to match
    the glibc of the image it will run in, and that image is not tagged
    `lager` until after the stop. The old container is unaffected: the build
    renames the new binary over the old, so it keeps its own inode.

    Exits _DAEMON_SCRIPT_SKIPPED when the tree has no such script (a target
    version that predates it); start_box.sh then builds as it always did.
    """
    return (
        f'cd ~/box && if [ -f {_DAEMON_SCRIPT} ]; then '
        f'LAGER_DAEMON_IMAGE={shlex.quote(image)} bash ./{_DAEMON_SCRIPT}; '
        f'else exit {_DAEMON_SCRIPT_SKIPPED}; fi'
    )


def _daemon_prebuild_verdict(returncode):
    """What the pre-stop daemon build came to, for the operator."""
    if returncode == 0:
        return 'OK', 'green'
    if returncode == _DAEMON_SCRIPT_SKIPPED:
        return 'skipped (start will build it)', 'yellow'
    return 'FAILED (start will retry)', 'yellow'

def _relative_to_box(tilde_path):
    """`~/box/lager/...` -> `lager/...`, the form both hashers feed sha256sum.

    The constants above stay written as `~/box/...` because that is what they
    mean on the box and what the flatten tests pin. Only the hashers need the
    relative form, and they need exactly the same one as each other.
    """
    return tilde_path.replace('~/box/', '', 1)


def _build_hash_shell_cmd(root='"$HOME/box"'):
    """Shell snippet that prints a hash of the docker-build inputs.

    Covers both the individual files in `_BUILD_HASH_INPUTS` and every file
    under `_BUILD_HASH_SOURCE_DIRS`. Missing files and directories are
    silently skipped (so the hash still works on box revisions without a
    requirements.txt). Prints an empty string if nothing matched, which we
    treat as "skip auto-invalidation".

    Paths are hashed RELATIVE to ~/box. `sha256sum` prints the path beside
    each digest, so absolute paths put the login user's home directory into
    the value: the same commit hashed differently under /home/alice/box and
    /home/bob/box, and the next update after a login-user change saw a
    mismatch and rebuilt an image that had not changed. The `cd` lives inside
    the `$(...)` so it cannot leak — this snippet is also spliced into the
    box-state probe, which runs further commands after it.

    The `[ -n "$out" ]` gate is what makes the "empty string when nothing
    matched" promise true; without it, an empty pipe into sha256sum would hash
    the empty string (`e3b0c44...`) and mask the no-files case. A box with no
    ~/box at all fails the `cd` and takes the same empty path.

    `sort -z` is required for determinism: `find` walks in filesystem order,
    which is not stable across boxes or across a tree that has been rewritten
    by the flatten. Sorting first means the same tree always produces the same
    hash. The path still appears in each line, so a rename or a deletion
    changes the hash — which is the point, since an additive-copy bug used to
    leave deleted files in the build context. Only the root is dropped.

    `root` is the shell expression for the tree to hash, `"$HOME/box"` by
    default. `lager box-config` passes the directory its bounce resolved,
    which can be ~/box/box (see commands/box/_start_script.py); hashing
    relative to it keeps the value comparable with /etc/lager/build-hash.

    `__pycache__` and `.pyc` files are excluded. They are derived artifacts
    regenerated on the box, so hashing them would make the value unstable and
    wipe the image on every run; any real change to a `.py` is caught by the
    `.py` itself.
    """
    paths = ' '.join(_relative_to_box(p) for p in _BUILD_HASH_INPUTS)
    dirs = ' '.join(_relative_to_box(d) for d in _BUILD_HASH_SOURCE_DIRS)
    return (
        'out=$(cd ' + root + ' 2>/dev/null && { '
        'for f in ' + paths + '; do '
        '[ -f "$f" ] && sha256sum "$f"; '
        'done; '
        'for d in ' + dirs + '; do '
        '[ -d "$d" ] && find "$d" -type f '
        "-not -path '*/__pycache__/*' -not -name '*.pyc' -print0 "
        '| sort -z | xargs -0 -r sha256sum; '
        'done'
        '; }); '
        '[ -n "$out" ] && echo "$out" | sha256sum | cut -d" " -f1'
    )


def _build_hash_at_ref_shell_cmd(git_ref):
    """Shell snippet: hash build inputs at ``git_ref`` without checking out.

    Emits the same aggregate sha256 as `_build_hash_shell_cmd` when the
    working tree matches ``git_ref`` for those files — ``sha256sum`` lines use
    the post-flatten paths RELATIVE to ~/box so they compose identically
    (including the deliberate double-count of Dockerfile/requirements: once via
    the individual inputs list, once via the source-tree walk). Missing blobs at
    the ref are skipped (same as a missing working-tree file). Empty output
    means nothing was measurable.

    Both hashers must agree on the path form, or every `--check` reports a
    rebuild that is not needed: the stored /etc/lager/build-hash comes from the
    working-tree hasher and is compared against this one.
    """
    # Sanitize: only allow refs that git will accept as a single argument
    # (branch, tag, SHA, origin/main). Reject shell metacharacters.
    if not _safe_git_ref(git_ref):
        return 'echo ""'
    # POSIX only — the remote login shell may be dash, and the repo's probe
    # tests execute these snippets under `sh`. No bash pattern substitution
    # and no `printf -v`.
    #
    # `git show | sha256sum` prints "<hash>  -"; the sed rewrites the "-" to
    # the working-tree path RELATIVE to ~/box, so each line is byte-identical
    # to what `sha256sum <file>` produces in `_build_hash_shell_cmd` (which
    # runs from inside ~/box). The aggregate then uses the same `out=$(...)` +
    # `echo "$out" | sha256sum` composition, so a ref whose blobs match the
    # working tree yields the same digest.
    clauses = []
    for git_path, abs_tilde in _BUILD_HASH_GIT_BLOBS:
        rel_path = _relative_to_box(abs_tilde)
        # `&&` inside a clause (skip missing blobs), `;` between clauses so a
        # missing requirements.txt does not suppress the Dockerfile line.
        clauses.append(
            f'git cat-file -e {git_ref}:{git_path} 2>/dev/null && '
            f'git show {git_ref}:{git_path} | sha256sum | '
            f'sed "s|  -$|  {rel_path}|"'
        )
    # Source-tree walk: same files as `find lager ... | sort -z` from inside
    # ~/box, but read from the git object database. Paths are mapped from the
    # pre-flatten git prefix (`box/lager/...`) to the post-flatten path
    # relative to ~/box (`lager/...`).
    src_prefix = _BUILD_HASH_GIT_SOURCE_PREFIX
    clauses.append(
        f'git ls-tree -r --name-only {git_ref} {src_prefix} 2>/dev/null | '
        f'grep -v "/__pycache__/" | grep -v "\\.pyc$" | sort | '
        f'while IFS= read -r path; do '
        f'rel="${{path#box/}}"; '
        f'git show {git_ref}:"$path" | sha256sum | sed "s|  -$|  $rel|"; '
        f'done'
    )
    return (
        'out=$(cd "$HOME/box" 2>/dev/null && { '
        + '; '.join(clauses)
        + '; }); [ -n "$out" ] && echo "$out" | sha256sum | cut -d" " -f1'
    )


def _read_build_hash(ssh_runner):
    """Return the sha256 of the box's *current* docker-build inputs.

    Used after a git update to recompute the hash against the freshly pulled
    Dockerfile/requirements — the upfront probe's value reflects the pre-pull
    tree, so it goes stale the moment code actually changes. When nothing was
    pulled the probe's value is still accurate and this round-trip is skipped.
    """
    r = ssh_runner(_build_hash_shell_cmd())
    return r.stdout.strip() if r.returncode == 0 else ''


def _read_build_hash_at_ref(ssh_runner, git_ref):
    """Return the sha256 of docker-build inputs at ``git_ref`` (no checkout)."""
    r = ssh_runner(_build_hash_at_ref_shell_cmd(git_ref))
    return r.stdout.strip() if r.returncode == 0 else ''


def _read_daemon_hash(ssh_runner):
    """Return the sha256 of the box's *current* daemon Rust sources and
    PicoTech headers.

    The daemon counterpart to `_read_build_hash`, for the same reason: the
    probe's value describes the pre-pull tree, and a Rust change would
    otherwise not be noticed until the run *after* the one that pulled it.
    """
    r = ssh_runner(_daemon_hash_shell_cmd())
    return r.stdout.strip() if r.returncode == 0 else ''


# --- Target-ref reads for --check ------------------------------------------
#
# The probe reads the box's working tree as it is *before* the fetch. A real
# update checks the target ref out first and then reads those files again, so
# a --check that kept the probe's values described the old tree: on a large
# version jump it could promise a daemon rebuild the update then skipped, or
# call the udev rules in sync when the update went on to install new ones.
# --check fetches the target ref already (Step 3); these read the same facts
# out of the object DB at that ref with `git show`, which changes nothing in
# the working tree.

# Git paths (pre-flatten, `box/` prefix) of the installed-file sources the
# probe compares, and the probe-fact key prefixes they feed.
_UDEV_RULES_GIT_PATH = 'box/udev_rules/99-instrument.rules'
_UDEV_RULES_INSTALLED = '/etc/udev/rules.d/99-instrument.rules'
_MODPROBE_CONF_GIT_PATH = 'box/modprobe_d/blacklist-usbtmc.conf'
_MODPROBE_CONF_INSTALLED = '/etc/modprobe.d/blacklist-usbtmc.conf'
_DAEMON_GIT_SOURCE_PREFIX = 'box/oscilloscope-daemon'


def _safe_git_ref(git_ref):
    """True when ``git_ref`` can be pasted into a shell command as one word."""
    return bool(git_ref) and not any(
        c in git_ref for c in ' \t\n\r;|&$`\\"\'<>(){}[]')


def _daemon_hash_at_ref_shell_cmd(git_ref, include=_DAEMON_SDK_INCLUDE):
    """Shell snippet: `_daemon_hash_shell_cmd`'s digest, with the daemon's
    Rust sources read at ``git_ref`` instead of from the working tree.

    Each `sha256sum` line carries the path the file will have after the
    checkout and flatten (``$HOME/box/oscilloscope-daemon/...``), and the
    PicoTech headers are hashed from disk as before, all in one sorted walk,
    so a checkout of ``git_ref`` hashes to the same value with either
    snippet. Empty output when the ref has no daemon sources (the working-tree
    snippet's "tree absent"), or when ``git_ref`` is not a plain ref.
    """
    if not _safe_git_ref(git_ref):
        return 'echo ""'
    prefix = _DAEMON_GIT_SOURCE_PREFIX
    sdk_dirs = ' '.join(f'{include}/{d}' for d in _DAEMON_SDK_DIRS)
    return (
        'out=$(cd "$HOME/box" 2>/dev/null && '
        f'_src=$(git ls-tree -r --name-only {git_ref} {prefix} 2>/dev/null '
        "| grep -v '/target/' | grep -v '/\\.git/') && "
        '[ -n "$_src" ] && { '
        'printf \'%s\\n\' "$_src" | while IFS= read -r p; do '
        'echo "$HOME/$p"; done; '
        'for d in ' + sdk_dirs + '; do '
        'if [ -d "$d" ]; then find "$d" -type f; fi; '
        'done; '
        '} | sort | while IFS= read -r f; do '
        # The leading `(` on each pattern is POSIX, and bash 3.2 (macOS
        # /bin/sh) needs it: without it the pattern's `)` ends the `$(...)`.
        f'case "$f" in ("$HOME"/{prefix}/*) '
        f'git show {git_ref}:"${{f#"$HOME"/}}" | sha256sum '
        '| sed "s|  -\\$|  $f|" ;; '
        '(*) sha256sum "$f" ;; esac; done'
        '); '
        '[ -n "$out" ] && echo "$out" | sha256sum | cut -d" " -f1'
    )


def _installed_file_at_ref_shell_cmd(git_ref, git_path, installed):
    """Shell snippet: whether ``installed`` matches ``git_path`` at ``git_ref``.

    Prints `SRC=1` and `SYNC=1|0` when the ref has the file, `SRC=0` and
    `SYNC=0` when it does not, and nothing for a ref that is not a plain ref
    (the caller then keeps the probe's values). The same comparison the probe
    makes with `diff -q` against the working tree.
    """
    if not _safe_git_ref(git_ref):
        return 'true'
    return (
        f'if git -C ~/box cat-file -e {git_ref}:{git_path} 2>/dev/null; then '
        'echo "SRC=1"; '
        f'if git -C ~/box show {git_ref}:{git_path} 2>/dev/null '
        f'| cmp -s - {installed}; then echo "SYNC=1"; else echo "SYNC=0"; fi; '
        'else echo "SRC=0"; echo "SYNC=0"; fi'
    )


def _target_ref_facts_shell_cmd(git_ref):
    """One round trip: the target-dependent probe facts, read at ``git_ref``.

    Emits `DAEMON=<hash>`, `UDEV_SRC=`, `UDEV_SYNC=`, `MODPROBE_SRC=` and
    `MODPROBE_SYNC=` lines; `_apply_target_ref_facts` folds them in.

    Emits nothing when the box cannot resolve ``git_ref`` to a commit, or
    when ``git_ref`` is not a plain ref. Each read below reports "absent" for
    a ref it cannot read (an empty daemon hash, `SRC=0`), and the snippet
    still exits 0, so without this guard an unreadable ref would replace the
    probe's values with "no daemon sources" and "rules file missing".
    """
    if not _safe_git_ref(git_ref):
        return 'true'

    def _tagged(tag, cmd):
        return f'{{ {cmd}; }} | sed "s/^/{tag}_/"'
    reads = '; '.join((
        f'echo "DAEMON=$({_daemon_hash_at_ref_shell_cmd(git_ref)})"',
        _tagged('UDEV', _installed_file_at_ref_shell_cmd(
            git_ref, _UDEV_RULES_GIT_PATH, _UDEV_RULES_INSTALLED)),
        _tagged('MODPROBE', _installed_file_at_ref_shell_cmd(
            git_ref, _MODPROBE_CONF_GIT_PATH, _MODPROBE_CONF_INSTALLED)),
    ))
    return (
        f'if git -C ~/box rev-parse -q --verify "{git_ref}^{{commit}}" '
        f'>/dev/null 2>&1; then {reads}; fi'
    )


# Output key -> probe fact it replaces. `*_SRC_PATH` becomes the post-flatten
# directory, which is where the update will find the file.
_TARGET_REF_FACT_KEYS = {
    'DAEMON': 'DAEMON_SOURCE_HASH',
    'UDEV_SRC': 'UDEV_SRC_RULES',
    'UDEV_SYNC': 'UDEV_IN_SYNC',
    'MODPROBE_SRC': 'MODPROBE_SRC_CONFS',
    'MODPROBE_SYNC': 'MODPROBE_IN_SYNC',
}


def _apply_target_ref_facts(stdout, facts):
    """Fold `_target_ref_facts_shell_cmd` output over the probed facts.

    Only keys the box answered are replaced, so a failed read leaves the
    probe's (working-tree) value rather than inventing one.
    """
    seen = {}
    for line in (stdout or '').splitlines():
        key, sep, value = line.strip().partition('=')
        if sep and key in _TARGET_REF_FACT_KEYS:
            seen[key] = value
    for key, value in seen.items():
        facts[_TARGET_REF_FACT_KEYS[key]] = value
    if 'UDEV_SRC' in seen:
        facts['UDEV_SRC_PATH'] = '~/box/udev_rules' if seen['UDEV_SRC'] == '1' else ''
    if 'MODPROBE_SRC' in seen:
        facts['MODPROBE_SRC_PATH'] = '~/box/modprobe_d' if seen['MODPROBE_SRC'] == '1' else ''
    return facts


def _udev_state(facts):
    """The probe's udev-rules facts as the verbose report words them."""
    if not facts.get('UDEV_SRC_PATH', ''):
        return 'source dir missing'
    if facts.get('UDEV_SRC_RULES') != '1':
        return 'rules file missing'
    return 'in sync' if facts.get('UDEV_IN_SYNC') == '1' else 'update needed'


def _modprobe_state(facts):
    """The probe's modprobe.d facts as the verbose report words them."""
    if not facts.get('MODPROBE_SRC_PATH', ''):
        return 'source dir missing (older box code)'
    if facts.get('MODPROBE_SRC_CONFS') != '1':
        return 'blacklist file missing'
    return 'in sync' if facts.get('MODPROBE_IN_SYNC') == '1' else 'update needed'


def _read_target_ref_facts(ssh_runner, git_ref, facts):
    """Replace the probe's working-tree facts with their values at ``git_ref``.

    For --check with a pull pending; read-only on the box.
    """
    r = ssh_runner(_target_ref_facts_shell_cmd(git_ref))
    if r.returncode == 0:
        _apply_target_ref_facts(r.stdout, facts)
    return facts


def _read_box_source_version(ssh_runner):
    """Return the `__version__` string declared in `cli/__init__.py` at the
    box's current HEAD, or empty.

    Reads via `git show HEAD:cli/__init__.py` so the value is available
    even on cone-mode-sparse-checkout boxes where the file isn't in the
    working tree but is still in the git object DB. The file is the
    actual source of truth in this repo — releases bump it first, then
    tag from there — so it tells us the current version even on untagged
    commits where `git describe` would only return the previous tag.
    """
    import re
    r = ssh_runner('git -C ~/box show HEAD:cli/__init__.py 2>/dev/null | grep "^__version__"')
    if r.returncode != 0:
        return ''
    m = re.match(r"""__version__\s*=\s*['"]([^'"]+)['"]""", r.stdout.strip())
    return m.group(1) if m else ''


def _read_deployed_ref_name(ssh_runner):
    """The ref name half of /etc/lager/ref (`main` of `main@b73aa66`), or ''.

    Tolerates banner/motd noise the way `_read_box_head_sha` does, by taking
    the last non-empty line.
    """
    r = ssh_runner('cat /etc/lager/ref 2>/dev/null')
    if r.returncode != 0:
        return ''
    lines = [line.strip() for line in (r.stdout or '').splitlines() if line.strip()]
    return lines[-1].split('@', 1)[0] if lines else ''


def _read_box_head_sha(ssh_runner):
    """Return the short commit SHA at the box's current HEAD, or empty.

    `git reset --hard` already prints "HEAD is now at <hash> <subject>" during
    a pull, and that line is parsed for the `--verbose` display. It is not
    reused here on purpose: it exists only on the pulled path, and an update
    that was already up to date never produces it. `/etc/lager/ref` has to be
    correct in both cases -- an "already up to date" run against a box whose
    ref file is missing or stale is exactly when someone is trying to find out
    what the box is running. One round-trip is worth less than two code paths.

    Tolerates banner/motd noise on stdout the way the probe parser does, by
    picking the line that actually looks like a SHA rather than assuming the
    output is clean.
    """
    import re
    r = ssh_runner('git -C ~/box rev-parse --short HEAD 2>/dev/null')
    if r.returncode != 0:
        return ''
    for line in (r.stdout or '').splitlines():
        candidate = line.strip()
        if re.fullmatch(r'[0-9a-f]{7,40}', candidate):
            return candidate
    return ''


# --- State files under /etc/lager ------------------------------------------
#
# What the CLI records about a deploy: the version number (`version`), the ref
# and commit that produced the code (`ref`), the docker-build inputs
# (`build-hash`), and where the running image came from (`image-source`).
_ETC_LAGER = '/etc/lager'
_STATE_FILE_NAMES = frozenset({'version', 'ref', 'build-hash', 'image-source'})


def _state_file_write_cmd(name, content, *, skip_if_identical=False,
                          directory=_ETC_LAGER):
    """Shell snippet that replaces ``<directory>/<name>`` with ``content``.

    One writer for every state file, shared by `lager update` and `lager
    install` so the two cannot record a deploy differently. install used to
    write the version and ref files through `sudo` over an interactive session,
    via a fixed name in /tmp, and never looked at the result: a failed write
    left the previous file in place while the command printed success.

    No sudo is needed. The deployment makes /etc/lager group-writable by the
    login user (owner www-data, group <login user>, setgid), and replacing a
    file needs write access to its directory only. So the content goes to a
    mktemp file in the same directory and `mv -f` renames it over the target:
    an atomic rename on one filesystem, which also works when the old file is
    owned by www-data and cannot be written in place. A temporary file that
    fails part way is removed rather than left behind.

    When the directory itself is not writable -- a box whose /etc/lager
    predates the group-writable layout -- the snippet falls back to writing the
    existing file in place, which is what the version writer always did. It
    exits non-zero only when neither path wrote the file.

    ``skip_if_identical`` makes the write a no-op, in the same round trip, when
    the file already holds exactly ``content``.

    ``directory`` exists so tests can run the snippet against a scratch
    directory; production callers never pass it.
    """
    if name not in _STATE_FILE_NAMES:
        raise ValueError(f'not a /etc/lager state file: {name!r}')
    target = shlex.quote(f'{directory}/{name}')
    template = shlex.quote(f'{directory}/.{name}.XXXXXX')
    value = shlex.quote(content)
    replace = (
        f'tmp=$(mktemp {template}) && '
        f'{{ {{ printf \'%s\\n\' {value} > "$tmp" && chmod 644 "$tmp" '
        f'&& mv -f "$tmp" {target}; }} || {{ rm -f "$tmp"; false; }}; }}'
    )
    write = f'{{ {replace}; }} || printf \'%s\\n\' {value} > {target}'
    if skip_if_identical:
        return f'[ "$(cat {target} 2>/dev/null)" = {value} ] || {{ {write}; }}'
    return write


# --- Box-state probe -------------------------------------------------------
#
# A single SSH round-trip that gathers every read-only fact the update flow
# needs, replacing ~11 individual test/cat/git/diff/stat calls. Each fact is
# emitted as a `LAGER_PROBE_<KEY>=<value>` line; the parser ignores anything
# without that prefix (motd banners, sudo lecture text, etc.).
_PROBE_PREFIX = 'LAGER_PROBE_'


def _probe_shell_script():
    """Shell script that prints `LAGER_PROBE_<KEY>=<value>` for every
    read-only fact the update flow needs about the box.

    Every fact is computed independently and guarded, so a missing file or
    failed sub-command yields an empty value instead of aborting the script
    — it exits 0 whenever SSH itself connected, and the parser treats absent
    keys as unknown.

    The build-hash inputs reflect the box's *current* (pre-pull) tree; after
    a git update the caller recomputes via `_read_build_hash`. The literal
    `LAGER_PROBE_` prefix below must stay in sync with `_PROBE_PREFIX`.
    """
    script = '''\
echo "LAGER_PROBE_OS=$(uname -s 2>/dev/null)"
if [ -d ~/box/.git ]; then echo "LAGER_PROBE_IS_GIT_REPO=1"; else echo "LAGER_PROBE_IS_GIT_REPO=0"; fi
echo "LAGER_PROBE_REMOTE_URL=$(git -C ~/box remote get-url origin 2>/dev/null)"
if [ -d ~/box/box ]; then echo "LAGER_PROBE_HAS_BOX_SUBDIR=1"; else echo "LAGER_PROBE_HAS_BOX_SUBDIR=0"; fi
echo "LAGER_PROBE_GIT_LOG=$(git -C ~/box log -1 --format='%h - %s (%cr)' 2>/dev/null)"
echo "LAGER_PROBE_BUILD_HASH_NEW=$(__BUILD_HASH_CMD__)"
echo "LAGER_PROBE_BUILD_HASH_STORED=$(cat /etc/lager/build-hash 2>/dev/null)"
echo "LAGER_PROBE_DAEMON_SOURCE_HASH=$(__DAEMON_HASH_CMD__)"
echo "LAGER_PROBE_DAEMON_HASH_STORED=$(cat ~/third_party/oscilloscope-daemon.hash 2>/dev/null)"
if [ -f ~/third_party/oscilloscope-daemon ]; then echo "LAGER_PROBE_DAEMON_BINARY=1"; else echo "LAGER_PROBE_DAEMON_BINARY=0"; fi
echo "LAGER_PROBE_DAEMON_SDK_HEADERS=$(__DAEMON_HEADERS_CMD__)"
echo "LAGER_PROBE_DAEMON_PICO_PRODUCTS=$(__DAEMON_PICO_CMD__)"
if [ -d ~/box/udev_rules ]; then _up=~/box/udev_rules
elif [ -d ~/box/box/udev_rules ]; then _up=~/box/box/udev_rules
else _up=""
fi
echo "LAGER_PROBE_UDEV_SRC_PATH=$_up"
if [ -n "$_up" ] && [ -f "$_up/99-instrument.rules" ]; then
  echo "LAGER_PROBE_UDEV_SRC_RULES=1"
  if diff -q "$_up/99-instrument.rules" /etc/udev/rules.d/99-instrument.rules >/dev/null 2>&1; then
    echo "LAGER_PROBE_UDEV_IN_SYNC=1"
  else
    echo "LAGER_PROBE_UDEV_IN_SYNC=0"
  fi
else
  echo "LAGER_PROBE_UDEV_SRC_RULES=0"
  echo "LAGER_PROBE_UDEV_IN_SYNC=0"
fi
# modprobe.d blacklist files (0.20.0+: usbtmc blacklist). Same shape as the
# udev probe above — find the source dir, check whether the specific file
# exists in /etc/modprobe.d/ and matches the source contents.
if [ -d ~/box/modprobe_d ]; then _mp=~/box/modprobe_d
elif [ -d ~/box/box/modprobe_d ]; then _mp=~/box/box/modprobe_d
else _mp=""
fi
echo "LAGER_PROBE_MODPROBE_SRC_PATH=$_mp"
if [ -n "$_mp" ] && [ -f "$_mp/blacklist-usbtmc.conf" ]; then
  echo "LAGER_PROBE_MODPROBE_SRC_CONFS=1"
  if diff -q "$_mp/blacklist-usbtmc.conf" /etc/modprobe.d/blacklist-usbtmc.conf >/dev/null 2>&1; then
    echo "LAGER_PROBE_MODPROBE_IN_SYNC=1"
  else
    echo "LAGER_PROBE_MODPROBE_IN_SYNC=0"
  fi
else
  echo "LAGER_PROBE_MODPROBE_SRC_CONFS=0"
  echo "LAGER_PROBE_MODPROBE_IN_SYNC=0"
fi
if lsmod 2>/dev/null | grep -q '^usbtmc'; then
  echo "LAGER_PROBE_USBTMC_LOADED=1"
else
  echo "LAGER_PROBE_USBTMC_LOADED=0"
fi
if [ -f /etc/sudoers.d/lagerdata-udev ]; then
  echo "LAGER_PROBE_SUDOERS_OWNER=$(stat -c '%u' /etc/sudoers.d/lagerdata-udev 2>/dev/null || stat -f '%u' /etc/sudoers.d/lagerdata-udev 2>/dev/null || echo UNKNOWN)"
else
  echo "LAGER_PROBE_SUDOERS_OWNER=NOTFOUND"
fi
if test -f __BOXCFG_SUDOERS_MARKER__ && sudo -n DEBIAN_FRONTEND=noninteractive apt-get --version >/dev/null 2>&1; then
  echo "LAGER_PROBE_BOXCFG_SUDOERS_OK=1"
else
  echo "LAGER_PROBE_BOXCFG_SUDOERS_OK=0"
fi
# Container liveness: 1 = the `lager` container is running, 0 = docker
# answered and it is not, empty = docker itself didn't answer (unknown;
# callers fail open). `docker ps` lists running containers only, and its
# name filter is a substring match, so exact-match the name on our side.
if _dps=$(docker ps --filter name=lager --format '{{.Names}}' 2>/dev/null); then
  echo "LAGER_PROBE_LAGER_RUNNING=$(printf '%s\n' "$_dps" | grep -cx lager)"
else
  echo "LAGER_PROBE_LAGER_RUNNING="
fi
__HOST_CLI_PROBE__
__HOST_PACKAGES_PROBE__
echo "LAGER_PROBE_ETC_VERSION=$(cat /etc/lager/version 2>/dev/null)"
if [ -f /etc/lager/with_usb202 ]; then echo "LAGER_PROBE_WITH_USB202=1"; else echo "LAGER_PROBE_WITH_USB202=0"; fi
# A box with neither USB-202 marker never chose; one that already uses the
# instrument keeps it. Same test as usb202_in_use in start_box.sh.
if [ ! -f /etc/lager/with_usb202 ] && [ ! -f /etc/lager/without_usb202 ] \
   && { grep -qiE 'usb-?202' /etc/lager/saved_nets.json 2>/dev/null \
        || grep -qx 09db /sys/bus/usb/devices/*/idVendor 2>/dev/null; }; then
  echo "LAGER_PROBE_USB202_IN_USE=1"
fi
# What the image in service holds: the container's image, else the `lager`
# tag. 1/0 from its lager.usb202 label, `none` for an image built before the
# label existed, absent when docker did not answer (unknown).
_lager_img=$(docker inspect --format '{{.Image}}' lager 2>/dev/null \
             || docker image inspect --format '{{.Id}}' lager 2>/dev/null) || _lager_img=""
if [ -n "$_lager_img" ] \
   && _lbl=$(docker image inspect --format '{{index .Config.Labels "lager.usb202"}}' "$_lager_img" 2>/dev/null); then
  case "$_lbl" in 1|0) ;; *) _lbl=none ;; esac
  echo "LAGER_PROBE_IMAGE_USB202=$_lbl"
fi
# The image this update replaces, and whether the publisher built it (it
# carries the version label) or this box did. Cleanup removes exactly that
# image, and clears the build cache only when the box had been building.
if [ -n "$_lager_img" ]; then
  echo "LAGER_PROBE_IMAGE_ID=$_lager_img"
  if _ver=$(docker image inspect --format '{{index .Config.Labels "__IMAGE_VERSION_LABEL__"}}' "$_lager_img" 2>/dev/null); then
    case "$_ver" in ''|'<no value>') echo "LAGER_PROBE_IMAGE_PUBLISHED=0" ;; *) echo "LAGER_PROBE_IMAGE_PUBLISHED=1" ;; esac
  fi
fi
'''
    return (
        script
        .replace('__BUILD_HASH_CMD__', _build_hash_shell_cmd())
        .replace('__DAEMON_HASH_CMD__', _daemon_hash_shell_cmd())
        .replace('__DAEMON_HEADERS_CMD__', _daemon_headers_shell_cmd())
        .replace('__DAEMON_PICO_CMD__', _pico_products_shell_cmd())
        .replace('__BOXCFG_SUDOERS_MARKER__', BOXCFG_SUDOERS_MARKER)
        .replace('__IMAGE_VERSION_LABEL__', _IMAGE_VERSION_LABEL)
        .replace('__HOST_CLI_PROBE__\n', HOST_CLI_PROBE_SNIPPET)
        .replace('__HOST_PACKAGES_PROBE__\n', host_packages_probe_snippet())
    )


def _host_packages_step(facts, ssh_host, username, ssh_runner):
    """Step 7c: install the host packages the probe found missing (BlueZ).

    Returns (status, color, warning-or-None). Never raises and never fails
    the update: a box the probe could not read is skipped, and a failure
    yields one warning naming the command to run on the box.
    """
    if 'HOST_PKGS_MISSING' not in facts:
        # A probe that did not answer is unknown, not missing.
        return 'SKIPPED (not probed)', 'yellow', None
    missing = facts.get('HOST_PKGS_MISSING', '').split()
    disabled = facts.get('HOST_SVCS_DISABLED', '').split()
    if not missing and not disabled:
        return 'OK', 'green', None
    res = ensure_host_packages(ssh_host, missing, disabled,
                               ssh_runner=ssh_runner, user=username)
    if res.ok:
        return f'OK ({res.message})', 'green', None
    reason = (res.message or '').strip().splitlines()[0] if res.message else 'unknown error'
    return 'FAILED', 'yellow', (
        f'Warning: could not set up host packages ({reason}). BLE needs them. '
        f'On the box ({ssh_host}) run: {res.manual_fix}')


def _host_ca_step(ssh_host, username, ssh_runner):
    """Upgrade the host's ca-certificates (see _host_ops.upgrade_ca_certificates).

    Returns (status, color, warning-or-None). Never raises and never fails
    the update: a failure yields one warning naming the command to run on
    the box.
    """
    res = upgrade_ca_certificates(ssh_host, ssh_runner=ssh_runner, user=username)
    if res.ok:
        return f'OK ({res.message})', 'green', None
    reason = (res.message or '').strip().splitlines()[0] if res.message else 'unknown error'
    return 'FAILED', 'yellow', (
        f'Warning: could not upgrade the host CA certificates ({reason}). '
        f'On the box ({ssh_host}) run: {res.manual_fix}')


def _modprobe_recheck_shell_cmd():
    """Re-derive the modprobe.d facts after the checkout, in one round trip.

    The box-state probe runs before the pull, so every modprobe.d fact it
    gathered describes the PREVIOUS checkout. Emits `PATH=`, `CONFS=`, `SYNC=`
    and `LOADED=` lines -- the same shape the udev re-check uses.

    At module level so it can be run against a fake box tree in a test. The
    re-check this replaces was inline, conditional, and had no coverage.
    """
    return (
        'if [ -d ~/box/modprobe_d ]; then _mp=~/box/modprobe_d; '
        'elif [ -d ~/box/box/modprobe_d ]; then _mp=~/box/box/modprobe_d; '
        'else _mp=""; fi; '
        'echo "PATH=$_mp"; '
        'if [ -n "$_mp" ] && [ -f "$_mp/blacklist-usbtmc.conf" ]; then '
        '  echo "CONFS=1"; '
        '  if diff -q "$_mp/blacklist-usbtmc.conf" '
        '       /etc/modprobe.d/blacklist-usbtmc.conf >/dev/null 2>&1; then '
        '    echo "SYNC=1"; else echo "SYNC=0"; fi; '
        'else echo "CONFS=0"; echo "SYNC=0"; fi; '
        'if lsmod 2>/dev/null | grep -q "^usbtmc"; then echo "LOADED=1"; '
        'else echo "LOADED=0"; fi'
    )


def _apply_modprobe_recheck(stdout, facts):
    """Fold `_modprobe_recheck_shell_cmd` output over the probed facts.

    Overwrites rather than fills in: every key here was gathered before the
    pull, and the point of re-running is that those values can now be stale.
    """
    for line in (stdout or '').splitlines():
        line = line.strip()
        if line.startswith('PATH='):
            facts['MODPROBE_SRC_PATH'] = line[5:]
        elif line.startswith('CONFS='):
            facts['MODPROBE_SRC_CONFS'] = line[6:]
        elif line.startswith('SYNC='):
            facts['MODPROBE_IN_SYNC'] = line[5:]
        elif line.startswith('LOADED='):
            facts['USBTMC_LOADED'] = line[7:]
    return facts


def _parse_probe_output(stdout):
    """Parse `LAGER_PROBE_<KEY>=<value>` lines into a dict.

    Tolerant by design: any line without the prefix is ignored (so a motd
    banner or sudo lecture can't corrupt the result), and a repeated key
    keeps its last value.
    """
    facts = {}
    for line in stdout.splitlines():
        if line.startswith(_PROBE_PREFIX):
            key, _, value = line[len(_PROBE_PREFIX):].partition('=')
            facts[key] = value
    return facts


def _pull_shell_script(target_version, git_ref, detach=False):
    """Step 4's git update — sparse-checkout fixups, checkout, and reset,
    chained into a single SSH call.

    ``detach`` (``--fork``) checks ``git_ref`` out as a detached HEAD instead
    of switching to the branch named ``target_version``: a fork ref lives under
    ``refs/lager/fork/`` and has no local branch, and moving the box's local
    ``main`` onto fork code would leave it there for the next plain update.

    `git checkout -f` so a prior flatten artifact (a root-level tracked
    file overwritten by box/<same-name>) doesn't block the switch.
    Observed on one box: flatten of a branch that had both root README.md
    and box/README.md left the root copy looking modified, and
    `git checkout main` failed with "local changes would be
    overwritten". Editing the on-box git tree by hand is not a
    supported workflow, so discarding such "modifications" is safe.

    The `cli` add materializes `~/box/cli` for the host-OS CLI install
    (see _host_cli). It is a directory pattern, so cone-mode
    sparse-checkout accepts it — unlike the single-file
    `cli/__init__.py` add it replaces, which cone mode (default since
    git 2.36) rejected with "fatal: ... is not a directory". The
    `|| true` keeps pre-2.26 git (no `sparse-checkout add` subcommand)
    from aborting the whole pull; on such a box the host-CLI step later
    finds `~/box/cli` missing and warns instead. udev_rules predates
    `add`-less gits in the field and stays strict.
    """
    return (
        'cd ~/box && '
        '{ git sparse-checkout list | grep -q "^udev_rules$" || '
        'git sparse-checkout add udev_rules; } && '
        '{ git sparse-checkout list | grep -q "^modprobe_d$" || '
        'git sparse-checkout add modprobe_d 2>/dev/null || true; } && '
        '{ git sparse-checkout list | grep -q "^cli$" || '
        'git sparse-checkout add cli 2>/dev/null || true; } && '
        + (f'git checkout -f --detach {shlex.quote(git_ref)} && '
           if detach else f'git checkout -f {target_version} && ')
        + f'git reset --hard {git_ref}'
    )


def _docker_build_line_summary(line):
    """Extract a short human label from a BuildKit / docker build log line.

    Returns None for noise (blank, pure progress hashes, cache hits with no
    payload). Used to feed ``ProgressBar.set_detail`` during the container
    build so the bar shows *what* is slow.
    """
    s = (line or '').strip()
    if not s:
        return None
    # BuildKit: "#15 3.2 Setting up nodejs (20.x)" or "#12 [5/20] RUN pip ..."
    if s.startswith('#'):
        # Drop the leading "#N" / "#N M.M" prefix.
        rest = s.lstrip('#').split(None, 1)
        if len(rest) < 2:
            return None
        payload = rest[1]
        # "#12 0.5 " timed lines — strip leading seconds if present.
        parts = payload.split(None, 1)
        if parts and parts[0].replace('.', '', 1).isdigit() and len(parts) > 1:
            payload = parts[1]
        payload = payload.strip()
        if not payload or payload.startswith('DONE ') or payload == 'CACHED':
            return None
        return payload[:60]
    # Classic builder / pip noise that still indicates progress.
    for prefix in (
        'Step ',
        'Collecting ',
        'Downloading ',
        'Building wheel ',
        'Installing collected',
        'Setting up ',
        'Unpacking ',
        'Compiling ',
        'Downloading crates',
        'Installing ',
    ):
        if s.startswith(prefix):
            return s[:60]
    return None


def _build_hash_mismatch(new_hash, stored_hash):
    """True when the docker-build inputs changed relative to the last
    successful build.

    Both values must be non-empty: an empty new hash means the probe couldn't
    measure the inputs, an empty stored hash means no successful build has
    recorded one — in either case auto-invalidation is skipped rather than
    guessed. A failed build stores the sentinel value 'FAILED' (never a real
    sha256), which forces a mismatch — and therefore a clean rebuild — on the
    next run.
    """
    return bool(new_hash) and bool(stored_hash) and new_hash != stored_hash


_Usb202State = collections.namedtuple(
    '_Usb202State', 'flag was_on on change image_lacks detected')


def _usb202_state(facts, with_usb202):
    """The box's USB-202 setting for this run, from the probe and the flag.

    ``flag`` is what to pass to start_box.sh (None: nothing, keep the box's
    choice). ``change`` means the image must be rebuilt even with the code in
    sync, for any of three reasons:

      * the flag turns it on or off;
      * a box with no marker either way already uses a USB-202 (a saved net
        naming one, or an MCC device on USB). Every image before the library
        was opt-in carried it, and a pull would drop it silently, so the box
        is treated as ``--with-usb202`` and start_box.sh records the marker
        (``detected``). ``--without-usb202`` leaves an opt-out marker, which
        the probe honours, so this never overrides an explicit choice;
      * the marker says on but the image in service lacks the library
        (``image_lacks``). The marker is what the box wants and the image's
        ``lager.usb202`` label what it has; they part when something other
        than this CLI rebuilt the image (an older CLI, a manual build). An
        image from before the label (``none``) counts as lacking it; an
        unknown one (docker did not answer) does not force a rebuild.
    """
    was_on = facts.get('WITH_USB202') == '1'
    detected = (with_usb202 is None and not was_on
                and facts.get('USB202_IN_USE') == '1')
    if detected:
        with_usb202 = True
    on = was_on if with_usb202 is None else with_usb202
    image_lacks = on and facts.get('IMAGE_USB202') in ('0', 'none')
    return _Usb202State(
        flag=with_usb202, was_on=was_on, on=on,
        change=on != was_on or image_lacks,
        image_lacks=image_lacks, detected=detected)


_DOCKER_IMAGE_ID_RE = re.compile(r'^sha256:[0-9a-f]{64}$')

# lager's own dangling images, all of them: those carrying box.Dockerfile's
# `lager.box` label, and the ones built before the label existed, known by the
# command every lager image has started since the first one,
# /usr/local/bin/start-services.sh. Dangling only (never a named image), and
# no -f, so Docker refuses any image a container still uses. An image pulled
# by digest is dangling until it is tagged `lager`, so this never runs between
# a pull and its tag. Identical in update.py, start_box.sh and
# setup_and_deploy_box.sh (test_image_cleanup pins it).
_LAGER_IMAGE_SWEEP = (
    'docker image prune -f --filter label=lager.box=1 >/dev/null 2>&1; for '
    'i in $(docker images -q --filter dangling=true 2>/dev/null); do case "'
    '$(docker image inspect --format "{{json .Config.Cmd}}" "$i" 2>/dev/nul'
    'l)" in *"/usr/local/bin/start-services.sh"*) docker rmi "$i" >/dev/nul'
    'l 2>&1;; esac; done; true'
)


def _image_cleanup_cmd(old_image_id):
    """Shell command removing the `lager` image an update replaced.

    Scoped to lager's own images. Docker on a box is shared: other services
    and the customer's own work keep images there, and the host-wide
    `docker image prune -f` this replaced removed every dangling image on
    the box, theirs included. So:

      * the replaced image, by the ID the probe read before the update, and
        only once `lager` points elsewhere (an unchanged cached build keeps
        the same ID, and `rmi` of that would untag the live image). No `-f`:
        Docker refuses an image a container still uses.
      * every other dangling lager image (_LAGER_IMAGE_SWEEP): labelled
        `lager.box`, or from before the label and known by lager's start
        command, so a box that piled them up is cleared in one update.
    """
    parts = []
    if old_image_id and _DOCKER_IMAGE_ID_RE.match(old_image_id):
        parts.append(
            f"_old={old_image_id}; "
            "_new=$(docker image inspect --format '{{.Id}}' lager 2>/dev/null); "
            'if [ -n "$_new" ] && [ "$_old" != "$_new" ]; then '
            'docker rmi "$_old" >/dev/null 2>&1 || true; fi')
    parts.append(_LAGER_IMAGE_SWEEP)
    return '; '.join(parts)


def _should_clear_build_cache(pulled, facts):
    """Whether a pulled update should clear the box's build cache.

    The build cache is host-wide: BuildKit's prune has no label filter, so
    `docker builder prune -af` takes every build's cache, the customer's
    included. It is worth that only when the box had been building lager
    (the image replaced lacks the publisher's version label), which is where
    35-56 GB of it was found. A box that already ran a published image has
    nothing of lager's left in it to clear, and an unknown image is left
    alone.
    """
    return bool(pulled) and facts.get('IMAGE_PUBLISHED') == '0'


def _rebuild_gate_verdict(facts, *, git_sync_confirmed, needs_pull,
                          needs_flatten, hash_mismatch, force,
                          daemon_needs_build=False, usb202_change=False):
    """Decide whether the update can stop before the container rebuild.

    Returns:
      'rebuild'        — source state demands the full stop/build/start path.
      'container-down' — source is in sync but the lager container is not
                         running (e.g. a previous update failed after the
                         containers were removed): rebuild so the box comes
                         back up, instead of falsely reporting success.
      'skip'           — in sync and running; safe to early-exit.

    The probe's LAGER_RUNNING fact is tri-state: '1' running, '0' definitely
    not running, ''/absent unknown (the docker probe itself failed). Only a
    definite '0' blocks the skip — unknown fails open, same philosophy as the
    BuildKit preflight.

    ``daemon_needs_build`` takes the rebuild path even when the Python tree
    is in sync, because the daemon binary is bind-mounted: replacing it under
    a running container leaves that container executing the old inode until
    it is recreated, so the swap has to happen while it is down. This is not
    as expensive as it sounds -- the daemon hash is deliberately absent from
    `must_wipe_image`, so the image survives and its `docker build` is a
    cache hit.
    """
    if not git_sync_confirmed or needs_pull or needs_flatten or hash_mismatch or force:
        return 'rebuild'
    if daemon_needs_build:
        return 'rebuild'
    # Turning USB-202 support on or off changes what the image holds, so it
    # needs a build even when the code is in sync.
    if usb202_change:
        return 'rebuild'
    if facts.get('LAGER_RUNNING', '') == '0':
        return 'container-down'
    return 'skip'


def _deps_preview(new_hash, stored_hash, *, force, needs_flatten,
                  is_rollback, commits_ahead, target_hash='', needs_pull=False):
    """What `--check` reports about the docker-build cache.

    Returns ``(status_text, rebuild_certain, unmeasured)``.

    Extracted from the preview block so the one property that matters can be
    tested directly: **this must never promise a cached build when
    `_rebuild_gate_verdict` would rebuild.** It used to, in the single most
    expensive case — a box still on the `box/` subdir layout printed
    "Deps: cache valid (no rebuild) / Estimated: ~90s (cached build)"
    immediately before a ten-minute clean rebuild.

    Three distinct failures were behind that:

    * `needs_flatten` was ignored here, though the gate treats it as a
      definite rebuild trigger. The flatten moves every source file, and the
      build hash is over `sha256sum` output — which prints each path beside
      its digest — so a moved file necessarily changes it.
    * `_build_hash_mismatch` returns False both for "measured, unchanged"
      and for "could not measure", and this rendered both as "cache valid".
    * The only digest on hand was the *pre-pull* working tree's, so a forward
      jump whose current tree still matched the stored hash read as "cache
      valid" however much the target ref changed the image recipe.

    ``target_hash`` closes the third: the same aggregate digest, measured
    against the ref about to be checked out and read straight out of the
    object DB without a checkout (`_read_build_hash_at_ref`). When a pull is
    coming and that measurement succeeded it — not the working tree — is what
    the build will be keyed on, which also turns the old "older ref may
    differ" guess into a measured answer. An empty ``target_hash`` means the
    measurement failed (sparse checkout, odd ref) and the pre-pull tree is
    all there is; that is reported as unknown rather than as cache-valid.

    `unmeasured` deliberately does NOT imply a rebuild: the gate does not
    treat it as one either, so predicting one would over-estimate exactly as
    badly as the old text under-estimated. It only stops the preview
    claiming knowledge it does not have.
    """
    # Whichever digest the upcoming build will actually be keyed on.
    at_target = bool(needs_pull and target_hash)
    measured = target_hash if at_target else new_hash

    unmeasured = not measured or not stored_hash
    rebuild_certain = _build_hash_mismatch(measured, stored_hash) or needs_flatten

    if force:
        return ('forced clean rebuild (--force: image + cargo/npm volumes wiped)',
                rebuild_certain, unmeasured)
    if _build_hash_mismatch(measured, stored_hash):
        what = 'target Dockerfile' if at_target else 'Dockerfile'
        return (f'will trigger fresh build ({what}, requirements or box source changed)',
                rebuild_certain, unmeasured)
    if needs_flatten:
        return ('will rebuild (flatten moves every source path)',
                rebuild_certain, unmeasured)
    if needs_pull and not target_hash:
        # A pull is coming and the target ref's build inputs could not be
        # read, so the pre-pull tree matching the stored hash proves nothing
        # about what the pull is going to land.
        return ('unknown until pull (could not hash target build inputs)',
                rebuild_certain, unmeasured)
    if not at_target and (is_rollback or commits_ahead > 0):
        # Probe measured the *current* (pre-pull) Dockerfile/requirements, so
        # a backward jump can still trigger a rebuild we can't predict
        # without actually pulling. Be honest about the unknown.
        return ('unknown until pull (older ref may differ)',
                rebuild_certain, unmeasured)
    if unmeasured:
        why = ('no successful build recorded yet' if measured
               else 'box source not where the probe looks')
        return (f'cache state unknown, auto-invalidation skipped ({why})',
                rebuild_certain, unmeasured)
    return ('cache valid (target matches last build)' if at_target
            else 'cache valid (no rebuild)', rebuild_certain, unmeasured)


def _deployed_version_stale(tree_version, etc_version_raw):
    """True when the box tree's version differs from the last version a
    successful update actually deployed (/etc/lager/version, `box|cli`
    format — written only after a successful rebuild+restart).

    Catches the tree-ahead-of-deploy state: an update that pulled and then
    exited before the container stop (BuildKit preflight failure, an
    interrupt in the pull->stop window) leaves the container serving the
    previous build while git reads as in sync and the container as running.
    Unknown on either side fails open (returns False) so legacy boxes with a
    missing/empty version file don't rebuild forever.
    """
    deployed = (etc_version_raw or '').split('|', 1)[0].strip()
    return bool(tree_version) and bool(deployed) and deployed != tree_version


# Progress-bar denominator. 18 steps always run; 3 are conditional (flatten,
# cached-image wipe, J-Link install). We use the max so the denominator never
# jumps mid-flight — light paths simply finish below 21/21 and `finish()`
# overrides with a full bar. Keep in sync with the `progress.update()` calls
# in `_update_logic`.
_PROGRESS_TOTAL_STEPS = 21



def _format_duration(seconds):
    """`45s`, `3m 07s` or `1h 02m 05s`: how the progress bar and the final
    summary both say how long an update took."""
    elapsed = int(seconds)
    if elapsed < 60:
        return f"{elapsed}s"
    if elapsed < 3600:
        return f"{elapsed // 60}m {elapsed % 60:02d}s"
    return f"{elapsed // 3600}h {(elapsed % 3600) // 60:02d}m {elapsed % 60:02d}s"


class ProgressBar:
    """The progress line `lager update` and `lager install` show without
    --verbose:

        ⠹ ███████████████▍············  7/21  Pulling image...       1m 02s

    A spinner, a hot-pink bar on a dim dotted track, the step count, the
    step, and the elapsed time against the right edge. The last frame drops
    the spinner and puts `done_text` ("Update Complete!") where the count
    was. One line, redrawn in place:

      * A frame rewrapped by a resize is erased whole before the next one
        (see _clear_previous), so dragging the window leaves no fragments.
      * Fitted to the terminal on every draw. The bar is 28, 20 or 10 cells
        by the terminal's width, so it keeps one size from step to step; a
        label too long for the rest is cut with an ellipsis, and the line
        never reaches the last column. A line that wraps leaves its first row behind on every
        redraw, because a carriage return only reaches the row it is on.
      * The bar moves within a step as well as between them. A step's share
        fills along 1 - e^(-t/30s) and stops at 90% of it, so a two-minute
        image pull visibly advances without claiming to be further on than
        it is; the next step starts from where the last one ended.
      * When stdout is a TTY a daemon thread redraws every 1/8 s, for the
        spinner and the clock. When it is not (piped, redirected, CI log)
        the thread does not start, and there is one frame per step.
      * Colour and the Unicode cells only where they will show: NO_COLOR, a
        dumb terminal or a non-UTF-8 stream gets the same line in plain ASCII.
    """

    CLEAR_LINE = '\033[2K'
    CURSOR_START = '\r'
    _TICK = 0.125
    _BAR_MAX, _BAR_MIN = 28, 10
    _EASE_SECONDS = 30.0
    _EASE_CAP = 0.9
    _SPIN_UTF8 = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    _SPIN_ASCII = '|/-\\'
    _EIGHTHS = ' ▏▎▍▌▋▊▉'
    _ANSI = re.compile(r'\033\[[0-9;]*m')

    def __init__(self, total_steps, done_text='Update Complete!'):
        self.total_steps = total_steps
        self.done_text = done_text
        self.current_step = 0
        self.current_task = ""
        self._base_task = ""
        self.start_time = time.time()
        self._step_started = self.start_time
        self._frame = 0
        # Visible width of the frame on screen, for _clear_previous.
        self._drawn = 0
        self._stop_event = threading.Event()
        self._render_thread = None
        self._tty = sys.stdout.isatty()
        encoding = (getattr(sys.stdout, 'encoding', None) or '').lower().replace('-', '')
        self._unicode = encoding.startswith('utf')
        self._color = (self._tty and not os.environ.get('NO_COLOR')
                       and os.environ.get('TERM') != 'dumb')
        truecolor = os.environ.get('COLORTERM', '').lower() in ('truecolor', '24bit')
        # Hot pink; the 256-colour cube's nearest (205) where 24-bit is unknown.
        self._pink = '\033[38;2;255;64;160m' if truecolor else '\033[38;5;205m'
        self._red = '\033[38;2;255;80;80m' if truecolor else '\033[38;5;203m'
        # Guards `_render` so the periodic thread's tick and a main-thread
        # `update()` can't interleave their stdout writes mid-frame.
        self._lock = threading.Lock()

    # -- colour and glyphs ---------------------------------------------

    def _c(self, code, text):
        return f'{code}{text}\033[0m' if self._color and text else text

    def _dim(self, text):
        return self._c('\033[2m', text)

    def _visible_len(self, text):
        return len(self._ANSI.sub('', text))

    def _cut(self, text, width):
        """The first `width` visible characters of `text`, colour kept."""
        out, seen = [], 0
        for part in re.split(r'(\033\[[0-9;]*m)', text):
            if part.startswith('\033['):
                out.append(part)
                continue
            take = part[:max(0, width - seen)]
            out.append(take)
            seen += len(take)
        return ''.join(out) + ('\033[0m' if self._color else '')

    # -- the periodic redraw ---------------------------------------------

    def _start_periodic_thread(self):
        """Spin up the redraw thread (idempotent). Only call on a TTY."""
        if self._render_thread is not None and self._render_thread.is_alive():
            return
        self._stop_event.clear()
        self._render_thread = threading.Thread(target=self._periodic_render, daemon=True)
        self._render_thread.start()

    def _stop_periodic_thread(self):
        """Stop the redraw thread if running (idempotent)."""
        if self._render_thread is None:
            return
        self._stop_event.set()
        self._render_thread.join(timeout=2)
        self._render_thread = None

    def _periodic_render(self):
        while not self._stop_event.wait(timeout=self._TICK):
            self._render()

    # -- the API the commands use ----------------------------------------

    def update(self, task_name):
        """Advance to the next step and render."""
        self.current_step += 1
        self._step_started = time.time()
        self._base_task = task_name
        self.current_task = task_name
        self._render()
        # Lazy-start the periodic thread on first step so we don't tick a
        # 0/N bar when nobody has called update() yet.
        if self._tty:
            self._start_periodic_thread()

    def set_detail(self, detail):
        """Refresh the in-flight label with a live detail suffix, e.g.
        ``Building container... [pip install ...]``. Does not advance the
        step counter. No-op when ``detail`` is empty."""
        detail = (detail or '').strip()
        if not detail:
            return
        if len(detail) > 50:
            detail = detail[:47] + '...'
        with self._lock:
            self.current_task = f'{self._base_task} [{detail}]'
        self._render()

    def _format_elapsed_time(self):
        return _format_duration(time.time() - self.start_time)

    def _terminal_cols(self):
        """Best-effort terminal width; 80 when it cannot be read."""
        try:
            return shutil.get_terminal_size(fallback=(80, 24)).columns
        except Exception:
            return 80

    # -- drawing ------------------------------------------------------------

    def _fraction(self):
        """How far along the bar is: whole steps done, plus the eased share
        of the one in progress."""
        if self.current_step <= 0:
            return 0.0
        done = min(self.current_step - 1, self.total_steps)
        t = max(0.0, time.time() - self._step_started)
        within = self._EASE_CAP * (1 - 2.718281828 ** (-t / self._EASE_SECONDS))
        return min(1.0, (done + within) / self.total_steps)

    def _bar(self, fraction, cells, color):
        fill = fraction * cells
        full = min(int(fill), cells)
        if self._unicode:
            part = self._EIGHTHS[int((fill - full) * 8)].strip() if full < cells else ''
            filled, track = '█' * full + part, '·' * (cells - full - len(part))
        else:
            filled, track = '#' * full, '.' * (cells - full)
        return self._c(color, filled) + self._dim(track)

    def _spinner(self):
        frames = self._SPIN_UTF8 if self._unicode else self._SPIN_ASCII
        self._frame += 1
        return self._c(self._pink, frames[self._frame % len(frames)])

    def _cells(self, room):
        """Bar width for this terminal: fixed while the width is, so the bar
        does not change size from one step to the next."""
        if room >= 100:
            return self._BAR_MAX
        if room >= 70:
            return 20
        return self._BAR_MIN

    def _line(self, mark, fraction, color, label):
        """`mark bar  label ... elapsed`: the elapsed time against the right
        edge, and a label too long for the space between cut with an
        ellipsis. The line stops one column short of the terminal's edge."""
        room = self._terminal_cols() - 1
        left = f'  {mark} {self._bar(fraction, self._cells(room), color)}  '
        right = self._format_elapsed_time()
        space = room - self._visible_len(left) - 2 - len(right)
        if space <= 0:
            return self._cut(left + right, room)
        if self._visible_len(label) > space:
            label = self._cut(label, space - 1) + ('…' if self._unicode else '.')
        pad = room - self._visible_len(left) - self._visible_len(label) - len(right)
        return f'{left}{label}{" " * pad}{right}'

    def _step_label(self):
        step = min(self.current_step, self.total_steps)
        count = self._dim(f'{step}/{self.total_steps}')
        return f'{count}  {self.current_task}' if self.current_task else count

    def _clear_previous(self):
        """Escape sequence that erases the frame on screen, wherever it is.

        A terminal that reflows on resize (Terminal.app, iTerm2, VS Code)
        rewraps the frame already drawn when the window narrows, so a frame
        drawn 120 columns wide stands on two rows at 70. Clearing only the
        cursor's row left the rest behind, a new fragment on every step of a
        drag. So: as many rows as that frame now takes at this width, cleared
        bottom up, ending at the start of the top one."""
        cols = max(1, self._terminal_cols())
        rows = max(1, -(-self._drawn // cols)) if self._drawn else 1
        return self.CLEAR_LINE + ('\033[1A' + self.CLEAR_LINE) * (rows - 1) + self.CURSOR_START

    def _render(self):
        """Draw the line in place. Held under `_lock` so the redraw thread
        and the main thread cannot interleave their writes."""
        with self._lock:
            line = self._line(self._spinner(), self._fraction(), self._pink,
                              self._step_label())
            sys.stdout.write(self._clear_previous() + line)
            self._drawn = self._visible_len(line)
            sys.stdout.flush()

    def finish(self, success=True):
        """Draw the closing frame and end the line."""
        self._stop_periodic_thread()
        with self._lock:
            # No mark on the last frame: the spinner's column is left blank
            # so the bar does not shift.
            if success:
                self.current_step = self.total_steps
                line = self._line(' ', 1.0, self._pink,
                                  self._c(self._pink, self.done_text))
            else:
                line = self._line(' ', self._fraction(), self._red,
                                  self._c(self._red, 'Failed'))
            sys.stdout.write(self._clear_previous() + line + '\n')
            self._drawn = 0
            sys.stdout.flush()

    def pause(self):
        """Stop the redraw and clear the line before anything else prints
        (an interactive prompt, a warning), so the next redraw cannot draw
        over it. Pair with `resume()`."""
        self._stop_periodic_thread()
        with self._lock:
            sys.stdout.write(self._clear_previous())
            self._drawn = 0
            sys.stdout.flush()

    def resume(self):
        """Restart the redraw after `pause()`. No-op when stdout isn't a TTY."""
        if self._tty:
            self._start_periodic_thread()


def _undetermined_exit_code(check):
    """Exit code for a failure that leaves the box's state unknown.

    `--check` documents three outcomes: 0 in sync, 1 an update is needed, 2
    the state could not be determined. But every failure below it exited 1
    too -- an SSH timeout, an unanswered probe, a box that is not a checkout,
    a failed fetch, a box another holder locked. A CI gate could therefore not
    tell a stale box from an unreachable one without matching on output text,
    which is exactly what the CI guide had to tell people to do.

    Outside `--check`, 1 remains the right code for a failed command and
    scripts test for it, so this widening applies only to the dry run.
    """
    return 2 if check else 1


def _update_logic(ctx, *, box, yes, version, verbose, check, force=False,
                  pull=False, no_pull=False, skip_picoscope=False, fork=None,
                  firewall_allow=(), with_usb202=None):
    """Core update logic behind `lager update`.

    Not a Click command itself — the thin Click wrapper at the bottom of this
    module adds option decorators and dispatches here.

    `force` does two things: it skips the "already up to date" early-exit so a
    box left in a half-updated state by a prior failed run can be re-updated,
    and it forces a clean rebuild (wiping the cached image and the cargo/npm
    persistence volumes) so no stale layer or toolchain survives the retry.
    """
    # Measured from here, so the summary's "in 3m 12s" covers the whole run.
    _update_started = time.monotonic()
    # This command is the "update the box" that the version-skew warning
    # would tell the operator to run.
    from ...core.version_skew import suppress_for_this_command
    suppress_for_this_command()
    from ...box_storage import update_box_version
    from ... import __version__ as cli_version

    # Helper for conditional output
    def log(message, nl=True, **kwargs):
        """Print message only in verbose mode."""
        if verbose:
            click.echo(message, nl=nl, **kwargs)

    def log_status(status, color):
        """Append a colored status to the current verbose line.

        Pairs with a preceding `log('...', nl=False)`; no-op unless --verbose.
        """
        if verbose:
            click.secho(f' {status}', fg=color)

    def log_error(message):
        """Always print errors."""
        click.secho(message, fg='red', err=True)

    # No --version: the release tag matching this CLI (see default_box_version).
    version_defaulted = not version
    target_version = version or default_box_version()

    # Resolve the version to git refs. A semver pin (with or without a leading
    # 'v') maps to the release TAG 'vX.Y.Z'; version branches are deprecated in
    # favour of tags (see RELEASE_PROCESS.md). Named branches use origin/<name>.
    # `target_version` is normalised (e.g. '0.18.5' -> 'v0.18.5') so the fetch,
    # checkout and user-facing messages all agree. `fetch_ref` is what we hand to
    # `git fetch origin` (an explicit tag refspec for tags; see resolve_version_ref).
    #
    # --fork fetches from <owner>/<repo> by URL into refs/lager/fork/ and checks
    # out detached; `origin` is never touched, so the next plain update is back
    # on lagerdata. A fork must name its ref: the default (this CLI's release
    # tag) almost never exists on a fork, and guessing would deploy the wrong
    # thing. Validated before any SSH so a bad value costs nothing.
    fork_source = None
    if fork:
        _fork_owner, _fork_repo = validate_fork(fork)
        fork = f'{_fork_owner}/{_fork_repo}'
        if version_defaulted:
            raise click.UsageError(
                '--fork needs --version: name the branch, tag or commit to deploy '
                f'from {fork}, e.g. --fork {fork} --version my-branch.'
            )
        fork_source = fork_url(_fork_owner, _fork_repo)
        target_version, git_ref, fetch_ref = resolve_fork_version_ref(target_version)
        # Fork code never gets a pre-built image: GHCR images are built from
        # lagerdata tags, so a fork tag of the same name would run lagerdata's
        # code. Same switch as --no-pull.
        no_pull = True
    else:
        target_version, git_ref, fetch_ref = resolve_version_ref(target_version)
    # What /etc/lager/ref records, and what the release-tag shortcuts below
    # key off. A fork's `v0.61.0` is not the v0.61.0 release, so it must not
    # be read as one when deciding the version number or the image to pull.
    deployed_ref_label = fork_ref_label(fork, target_version)
    release_version = '' if fork else target_version

    # Use the default box only when --box was not given. `--box ""` goes on
    # to the resolver, which refuses it.
    if box is None:
        box = get_default_box(ctx)

    box_name = box

    # Resolve box name to IP address.
    #
    # The resolver exits for a name it cannot resolve, and `_check_box_lock`
    # inside it raises SystemExit(1) when another holder has the box. Under
    # `--check` both mean "the state could not be determined", so both become
    # 2 here. This is the one such failure raised from shared code every other
    # command also calls, so it is converted at this call site rather than in
    # the resolver, where it would change what `lager uart`, `lager python`
    # and the rest exit with.
    try:
        resolved_box = resolve_and_validate_box(ctx, box)
    except SystemExit as exc:
        if check and exc.code == 1:
            ctx.exit(2)
        raise

    # A loopback address on a Mac that holds a local install record is the
    # Box installed on that Mac; any other loopback address on a Mac is a
    # port forward (refused below). False on every other platform, where
    # everything below is unchanged.
    from ._local_install import (
        forwarded_loopback,
        forwarded_loopback_error,
        is_local_target,
        update_locally,
    )
    if is_local_target(resolved_box):
        if firewall_allow:
            click.secho('Ignoring --firewall-allow: the Box on this Mac is published on '
                        'loopback only.', fg='yellow')
        update_locally(ctx, version=version, yes=yes, check=check, fork=fork)
        return
    # A loopback Box with no install on this Mac is reached through a port
    # forward; SSH to its address would reach this Mac, not the Box.
    # Under --check, 1 means "this Box needs an update", so this exits 2.
    if forwarded_loopback(resolved_box):
        raise forwarded_loopback_error(resolved_box, 'update', exit_code=2 if check else 1)

    # The stored user for a saved name, else the one saved for this IP (an
    # IP or the default box never matches a name), else 'lagerdata'.
    from ..box._ssh import resolve_box_user
    username = (get_box_user(box) if box else None) or resolve_box_user(resolved_box)

    # A saved Box recorded as a Mac at install is updated by its own steps.
    # Decided from the saved record alone; no Linux Box records a platform.
    from ._remote_macos import saved_macos_box
    if saved_macos_box(resolved_box):
        from ._remote_macos import update_remote_macos
        update_remote_macos(ctx, ip=resolved_box, user=username, version=version,
                            yes=yes, check=check, fork=fork,
                            firewall_allow=firewall_allow)
        return
    # Refused before anything runs. A Mac with no saved record is found only
    # by the probe further down, so it is refused here too: `lager install`
    # saves the record.
    if firewall_allow:
        raise click.UsageError(
            "--firewall-allow applies only to a Box saved as a remote Mac (by "
            "`lager install`). A Linux Box's UFW firewall is set up by "
            "`lager install` (see --corporate-vpn).")

    ssh_host = f'{username}@{resolved_box}'

    # Display update information (always show this)
    click.echo()
    click.secho('Box Update', fg='blue', bold=True)
    click.echo(f'Target:  {box_name} ({resolved_box})')
    click.echo(f'Version: {target_version}')
    if fork:
        click.echo(f'Fork:    {fork} (not lagerdata/lager)')
    if verbose:
        click.echo(f'CLI:     {cli_version}')
    if version_defaulted:
        from ...update_check import newer_release
        click.secho(default_version_notice(
            target_version, newer=newer_release(cli_version)), fg='cyan')
    click.echo()

    # Confirm before proceeding (skipped in --check: the dry-run is read-only,
    # so there's nothing to confirm).
    if not yes and not check:
        if not click.confirm('This will update the box code and restart services. Continue?'):
            click.secho('Update cancelled.', fg='yellow')
            ctx.exit(0)

    # Initialize progress bar (only in non-verbose mode). See
    # `_PROGRESS_TOTAL_STEPS` for why the denominator is the max step count.
    # --check changes nothing, so its bar must not end on "Update Complete!".
    _bar_done = 'Check Complete!' if check else 'Update Complete!'
    progress = None if verbose else ProgressBar(
        total_steps=_PROGRESS_TOTAL_STEPS, done_text=_bar_done)

    if not verbose:
        click.echo()  # Blank line before progress bar

    # Step 1: Check SSH connectivity
    if progress:
        progress.update("Checking SSH...")
    log('Checking SSH connectivity...', nl=False)

    import os
    key_file = os.path.expanduser('~/.ssh/lager_box')
    use_interactive_ssh = False
    use_explicit_key = False
    # Reachable on one of the operator's own identities, on a box whose keys a
    # control plane manages. Neither of the two flags above fits: there is no
    # lager_box key to name with -i, and no password to prompt for. Without a
    # third state this box fell into "SSH key not configured" and was offered
    # a key install it did not need -- which is how a managed box grew a loose
    # lager-box-access line on every update.
    control_plane_key = False

    def setup_ssh_key():
        """Create lager_box key if needed and copy to box. Returns True if successful."""
        nonlocal use_explicit_key

        # Create key if it doesn't exist. Shared with `lager ssh-setup` via
        # ensure_lager_box_keypair so the key type/comment can't drift between
        # the two provisioning paths; it raises on failure, which we translate
        # to this function's bool-return contract.
        if not os.path.exists(key_file):
            click.echo()
            click.echo('Creating SSH key...')
        try:
            if ensure_lager_box_keypair(key_file):
                click.secho('SSH key created', fg='green')
        except LagerError:
            log_error('Error: Failed to create SSH key')
            return False
        except FileNotFoundError:
            click.secho('ssh-keygen not found. Install OpenSSH client tools.', fg='red')
            click.echo('  Windows: Settings → System → Optional Features → "OpenSSH Client"')
            return False

        # Copy key to box using ssh directly — ssh-copy-id is a POSIX shell
        # script not available on Windows, even when Git for Windows is installed.
        # A hardened box takes no password, so there is nothing to prompt
        # for and nothing ssh could install. Saying so beats offering a
        # prompt that never comes and then reporting a wrong password.
        if box_accepts_a_password(ssh_host) is False:
            click.echo()
            click.secho(
                'This box accepts only key authentication, so a key cannot '
                'be installed from here.', fg='yellow')
            click.secho(
                '  If a control plane manages it, ask an admin to grant you '
                'access there — your key is installed on every box you are '
                'granted.', fg='yellow')
            return False

        click.echo()
        click.echo('Copying SSH key to box (enter password when prompted):')
        try:
            pub_key = open(f'{key_file}.pub').read().strip()
        except OSError as e:
            click.secho(f'The CLI did not read the public key {key_file}.pub: {e}', fg='red')
            return False

        remote_cmd = (
            f'mkdir -p ~/.ssh && echo {shlex.quote(pub_key)} >> ~/.ssh/authorized_keys'
            ' && chmod 600 ~/.ssh/authorized_keys'
        )
        try:
            copy_result = subprocess.run(
                [
                    'ssh',
                    '-o', 'StrictHostKeyChecking=accept-new',
                    '-o', 'ConnectTimeout=30',
                    ssh_host,
                    remote_cmd,
                ],
                timeout=300,  # 5 minutes — allow time for user to enter password
            )
        except (FileNotFoundError, OSError):
            click.echo()
            click.secho('ssh not found on this system.', fg='red')
            click.echo('Install the OpenSSH client:')
            click.echo('  Windows: Settings → System → Optional Features → "OpenSSH Client"')
            return False

        try:
            # Presence, not authentication: a login here would succeed on the
            # operator's own identity whether or not the append landed.
            _key_works = (
                copy_result.returncode == 0
                and key_installed_on_box(ssh_host, key_path=key_file) is not False
            )
        except OSError:
            _key_works = False
        if _key_works:
            # Only now can the box be asked whether a control plane owns its
            # keys — the question needs a connection, and until this moment
            # there wasn't one. A managed box gets the key taken straight back
            # out: it was installed to ask, not to keep, and leaving it is how
            # a box grows a standing credential its control plane never
            # granted and cannot revoke.
            #
            # ssh-setup has refused this since the same key worked there;
            # `lager update` is the command an operator actually runs, and it
            # was still planting them. The window is a box that is managed but
            # not yet hardened — after hardening the password check above
            # refuses first, because there is no password to install with.
            if box_has_control_plane(ssh_host):
                removed = remove_lager_box_key(ssh_host, key_path=key_file)
                click.echo()
                click.secho(
                    'This box\'s SSH keys are managed by a control plane, so '
                    'the key just installed is one it does not know about.',
                    fg='yellow')
                if removed:
                    click.secho('  The key is gone again; the box is as '
                                'it was found.', fg='yellow')
                else:
                    click.secho('  The removal FAILED — the key is still in '
                                'the box\'s authorized_keys, outside that '
                                'control plane\'s management.', fg='yellow')
                click.secho(
                    '  Ask an admin to grant you access there instead; your '
                    'key is installed on every box you are granted, and '
                    'removed again when you are not.', fg='yellow')
                return False

            click.echo()
            click.secho('SSH key installed successfully!', fg='green')
            click.echo('Future connections will not require a password.')
            click.echo()
            use_explicit_key = True
            register_key_or_warn()
            return True

        click.secho('Failed to set up SSH key.', fg='yellow')
        return False

    def register_key_or_warn():
        """Publish the key into the box's key directory.

        Appending to authorized_keys installs the key; only a `.pub` in
        /etc/lager/authorized_keys.d survives another key manager rebuilding
        that file. Best-effort — the key is already working when this runs —
        but warned about, because the failure is invisible until the rebuild.

        Delegated rather than reimplemented: one copy of this warning went
        on recommending a sudoers grant to control-plane-managed boxes long
        after the other stopped, which is the drift the shared function
        exists to prevent.
        """
        # The managed-box note asks nothing of the operator; outside
        # --verbose it only broke the progress bar.
        register_or_warn(ssh_host, key_path=key_file, quiet_when_managed=not verbose)

    try:
        # First try with the lager_box key if it exists. Same unattended
        # probe `lager ssh-setup` uses, so "does the key already work?" is
        # answered identically in both commands.
        # "Is the key on the box?", not "did something authenticate?". The
        # latter is satisfied by any identity ssh offers — including a
        # `Host *` IdentityFile from ssh_config — so it answered yes on
        # boxes this key had been purged from, and update then skipped the
        # setup that would have put it back.
        # `is True`, not truthiness and NOT `is not False`. Only a confirmed
        # key may take this branch, because it does three things at once:
        # marks the key usable for every later SSH, reports OK, and registers
        # the key on the box.
        #
        # The original defect here was that a WORKING key could be reported
        # missing -- but the cause was the probe not offering the key to its
        # own SSH, which is fixed in key_installed_on_box. With that in place
        # a box that has the key answers True, so None no longer means "we
        # could not ask a box that has it". It means no identity authenticated
        # at all, which on a real fleet is overwhelmingly "this box has no key
        # yet": without the key you cannot log in to discover the key is
        # missing, so absence arrives as None far more often than as False.
        #
        # Letting None through here was measured to be worse than the bug it
        # was meant to fix. It reported "SSH key works" about a box that never
        # authenticated, ran register_key_or_warn() against it, replaced the
        # actionable "SSH key not configured" message with a bare Permission
        # denied several steps later, changed --check's exit from 2 to 1, and
        # left no path by which `lager update` could offer to install a key at
        # all. False and None differ in what we can claim, not in whether a
        # usable key exists -- so both must reach the setup path below.
        key_probe = (
            key_installed_on_box(ssh_host, key_path=key_file)
            if os.path.exists(key_file) else False
        )
        if key_probe is True:
            use_explicit_key = True
            log_status('OK', 'green')
            # Repairs a box whose key predates registration.
            register_key_or_warn()
        elif key_probe is False and box_has_control_plane(ssh_host):
            # False means the box answered, so an identity authenticated to
            # ask -- ssh's own defaults, since lager_box is what failed. Pass
            # no -i and they are offered again on every later connection.
            # Deliberately not attempted for None: that box answered nothing,
            # so there is no identity to keep using and no way to know it is
            # managed. It keeps the setup path below, unchanged.
            control_plane_key = True
            log_status('OK', 'green')
            click.secho(
                "  (using your control-plane key; this box's SSH keys are "
                'managed, so Lager installs none of its own)',
                fg='green',
            )

        # If lager_box key didn't work for this box, we need to set it up
        if not use_explicit_key and not control_plane_key:
            if progress:
                progress.finish(success=False)
            click.echo()  # New line after progress bar
            click.secho('SSH key not configured for this box', fg='yellow')
            if key_probe is None:
                # The probe could not authenticate, so it cannot distinguish
                # "no key" from "box unreachable". Say so instead of asserting
                # the key is absent -- but still take this path, because
                # neither case has a usable key. The headline above is left
                # exactly as it was: it is what the exit-2 contract and any
                # script watching this output already key on.
                click.secho(
                    '  (the box did not answer the probe, so it can be down '
                    'rather than missing the key)', fg='yellow')
            click.echo()

            if check:
                click.secho("Run 'lager update --box ...' (without --check) to set up the SSH key first.", fg='yellow')
                ctx.exit(2)

            if yes or click.confirm('Set up SSH key for this box? (requires password once, then never again)'):
                if setup_ssh_key():
                    # Key setup successful, reinitialize progress bar
                    if not verbose:
                        progress = ProgressBar(total_steps=_PROGRESS_TOTAL_STEPS, done_text=_bar_done)
                        progress.current_step = 1
                else:
                    # Key setup failed, ask if they want to continue with password
                    click.echo()
                    # Not offered when the box takes no password: it is the
                    # same dead end the key setup just hit, and accepting it
                    # only moves the failure further down the run.
                    if box_accepts_a_password(ssh_host) is False:
                        click.secho(
                            'Password authentication is not available on this '
                            'box either.', fg='yellow')
                        # Not a bare 1: under --check this leaves the box's
                        # state undetermined, which is what 2 means. A CI gate
                        # must be able to tell "no way in" from "an update is
                        # needed" without matching on output text.
                        ctx.exit(_undetermined_exit_code(check))
                    if yes or click.confirm('SSH key setup failed. Continue with password authentication?'):
                        use_interactive_ssh = True
                        if not verbose:
                            progress = ProgressBar(total_steps=_PROGRESS_TOTAL_STEPS, done_text=_bar_done)
                            progress.current_step = 1
                    else:
                        click.secho('Update cancelled.', fg='yellow')
                        ctx.exit(0)
            else:
                click.secho('Update cancelled.', fg='yellow')
                ctx.exit(0)

        # At this point we should have either key-based or password-based auth ready
        if not use_explicit_key and not use_interactive_ssh and not control_plane_key:
            # This shouldn't happen, but just in case
            log_error('Error: No SSH authentication method available')
            ctx.exit(_undetermined_exit_code(check))

    except (Exit, Abort):
        # click's control-flow exceptions subclass RuntimeError, so the broad
        # `except Exception` below catches every deliberate ctx.exit() raised in
        # this block -- rendering a designed exit as a traceback plus
        # `Error: <code>`, and rewriting the code to 1. That collapsed
        # `--check`'s rc 2 ("could not probe the box") into rc 1 ("an update is
        # available"), a claim the command was in no position to make.
        # Re-raise before the generic handler can see them.
        if progress:
            progress.finish(success=False)
        raise
    except subprocess.TimeoutExpired:
        if progress:
            progress.finish(success=False)
        log_error(f'Error: Connection to {ssh_host} timed out')
        ctx.exit(_undetermined_exit_code(check))
    except Exception as e:
        import traceback as _tb
        tb_str = _tb.format_exc()
        try:
            if progress:
                progress.finish(success=False)
        except Exception:
            pass
        # The traceback is signal for a genuine crash and noise for everything
        # else, and it goes to stdout -- so it corrupts anything piping this
        # command. Behind --verbose, and on stderr.
        if verbose:
            click.echo(tb_str, err=True)
        log_error(f'Error: {str(e)}')
        ctx.exit(_undetermined_exit_code(check))

    # Multiplex all subsequent SSH commands over a single TCP connection.
    # ControlMaster=auto starts the master on the first call (which is
    # `run_ssh_command_with_output` below) and reuses it for everything else.
    # ControlPersist=10m keeps it alive briefly past command exit so a
    # follow-up `lager hello` reuses it for free.
    _ssh_pool = get_ssh_connection_pool()
    _ssh_control_path = _ssh_pool.get_control_path(ssh_host)
    # StrictHostKeyChecking=accept-new auto-trusts a first-seen host key (matching
    # the ssh-copy-id / key-check setup phases) so a box that isn't yet in
    # known_hosts doesn't fail these BatchMode calls with "Host key verification
    # failed". It also survives environments where known_hosts can't be persisted
    # (e.g. a devenv where it's a single-file bind mount and ssh's atomic replace
    # errors with "Invalid cross-device link"): accept-new lets the connection
    # proceed despite the write failure.
    if sys.platform == 'win32':
        # ControlPath is a Unix-domain socket — Windows OpenSSH treats any ControlPath
        # value as a literal filename and then fails at getsockname() with
        # "Not a socket". ServerAliveInterval also triggers getsockname on some
        # Windows builds when stdout/stderr are piped. Use the minimal safe set.
        _ssh_mux_opts = [
            '-o', 'ControlMaster=no',
            '-o', 'StrictHostKeyChecking=accept-new',
            '-o', 'ConnectTimeout=10',
        ]
    else:
        _ssh_mux_opts = [
            '-o', 'StrictHostKeyChecking=accept-new',
            '-o', 'ConnectTimeout=30',
            '-o', 'ControlMaster=auto',
            '-o', f'ControlPath={_ssh_control_path}',
            '-o', 'ControlPersist=10m',
            '-o', 'ServerAliveInterval=30',
            '-o', 'ServerAliveCountMax=3',
        ]

    # Tear down any leftover control master for this host before the first
    # probe. A socket orphaned by an earlier interrupted/failed run (or one
    # whose auth state is stale) gets silently reused by ControlMaster=auto,
    # and the multiplexed session inherits its broken state — surfacing as a
    # confusing "Permission denied (publickey,password)" on the probe even
    # though the key authenticates fine on a fresh connection. Ask the master
    # to exit, then unlink the socket if it lingers; both are best-effort.
    if sys.platform != 'win32':
        try:
            subprocess.run(
                ['ssh', '-o', f'ControlPath={_ssh_control_path}', '-O', 'exit', ssh_host],
                capture_output=True, timeout=10,
            )
        except (subprocess.SubprocessError, OSError):
            pass
        try:
            if os.path.exists(_ssh_control_path):
                os.remove(_ssh_control_path)
        except OSError:
            pass

    # Helper function to run SSH commands
    def run_ssh_command_with_output(cmd, timeout_secs=120):
        """Run an SSH command and capture output."""
        ssh_cmd = ['ssh']
        if use_explicit_key:
            ssh_cmd.extend(['-i', key_file])
        elif control_plane_key:
            # Name the identities explicitly. Passing none lets an ssh_config
            # IdentityFile narrow the list to keys this box does not hold —
            # the probe reached it only because it named the defaults itself.
            ssh_cmd.extend(working_identity_args())
        if not use_interactive_ssh:
            ssh_cmd.extend(['-o', 'BatchMode=yes'])
        ssh_cmd.extend(_ssh_mux_opts)
        ssh_cmd.append(ssh_host)
        ssh_cmd.append(cmd)
        return subprocess.run(ssh_cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout_secs)

    def run_ssh_command_interactive(cmd, timeout_secs=300, allow_sudo_prompt=False):
        """Run an SSH command that may require sudo password input.

        This function allocates a pseudo-terminal (-t) to allow interactive
        password prompts when using password authentication mode.

        Args:
            cmd: Command to run on remote host
            timeout_secs: Timeout in seconds
            allow_sudo_prompt: If True, don't use BatchMode even if SSH keys work
                             (allows sudo password prompts)
        """
        # -t for the prompt. LogLevel=ERROR because with a terminal ssh says
        # "Shared connection to <box> closed." as the session ends, a line in
        # the middle of the progress bar that tells the user nothing; errors
        # still print.
        ssh_cmd = ['ssh', '-t', '-o', 'LogLevel=ERROR']
        if use_explicit_key:
            ssh_cmd.extend(['-i', key_file])
        elif control_plane_key:
            # Name the identities explicitly. Passing none lets an ssh_config
            # IdentityFile narrow the list to keys this box does not hold —
            # the probe reached it only because it named the defaults itself.
            ssh_cmd.extend(working_identity_args())
        # Only use BatchMode if we don't need sudo prompts
        if not use_interactive_ssh and not allow_sudo_prompt:
            ssh_cmd.extend(['-o', 'BatchMode=yes'])
        ssh_cmd.extend(_ssh_mux_opts)
        ssh_cmd.append(ssh_host)
        ssh_cmd.append(cmd)
        # Don't capture output - let it stream to terminal for interactive prompts
        return subprocess.run(ssh_cmd, timeout=timeout_secs)

    def write_box_version_file(box_cli_version_value):
        """Write /etc/lager/version on the box. Idempotent (no-op if content matches).

        Returns True on success, False on failure (caller decides whether to
        treat as fatal). Retries the actual write up to 3 times with backoff.

        This used to live inline at the end of the update flow; extracted so
        the early-exit "already up to date" branch can also reconcile the
        on-box version file with the local cache — the previous behavior
        skipped this and was the primary cause of users having to run
        `lager update` 2-3 times before it stuck.
        """
        if not box_cli_version_value:
            return True
        version_content = f'{box_cli_version_value}|{cli_version}'

        # One round-trip per attempt: `skip_if_identical` makes the write a
        # no-op when the file already matches, folding the old separate
        # read-then-write into a single command. The file is replaced rather
        # than written in place, so a version file that a `sudo tee` left
        # root-owned no longer blocks every later update.
        write_cmd = _state_file_write_cmd(
            'version', version_content, skip_if_identical=True)
        for attempt in range(3):
            result = run_ssh_command_with_output(write_cmd, timeout_secs=30)
            if result.returncode == 0:
                return True
            if attempt < 2:
                time.sleep(5)
        return False

    def store_build_hash(hash_value):
        """Persist the docker-build-inputs hash to /etc/lager/build-hash.

        Returns True on success, False on failure (caller decides whether to
        warn). Retries up to 3 times with backoff, like write_box_version_file.

        The file is bind-mounted from the host into the container and can end up
        owned by www-data (the container's runtime user); the SSH user
        (lagerdata) is not in that group, so a plain `echo > /etc/lager/build-hash`
        fails with EACCES and — when the write was unchecked — left a stale hash
        that made every subsequent `lager update` rebuild needlessly. Step 10 has
        already made /etc/lager group-writable by this user (owner www-data,
        group <box user>, setgid), so we write a temp file in that dir and
        `mv -f` it over the target: unlinking the old file needs only
        directory-write, and the replacement is owned by
        lagerdata, so future runs can overwrite it directly. Same-filesystem mv
        is an atomic rename. The mktemp template's trailing X's must stay at the
        end of the name.
        """
        if not hash_value:
            return True
        write_cmd = _state_file_write_cmd('build-hash', hash_value)
        for attempt in range(3):
            result = run_ssh_command_with_output(write_cmd, timeout_secs=30)
            if result.returncode == 0:
                return True
            if attempt < 2:
                time.sleep(5)
        return False

    def store_image_source(value):
        """Record WHERE the running `lager` image came from, in
        /etc/lager/image-source (``ghcr:sha256:...`` or ``local:<hash>:usb202=<0|1>``).

        Best-effort: nothing gates on this file, so a failed write is not
        worth warning about.

        /etc/lager/build-hash cannot answer this question. It hashes
        box.Dockerfile + requirements.txt from the box's own tree, which is
        the same whether the image was built here or pulled — so it cannot
        distinguish the two, and it cannot notice a republished tag whose
        contents moved underneath it (`python:3.12-slim-bookworm` is a moving
        base, and pip re-resolves transitive deps on every rebuild). Recording
        the digest gives the exact bytes running on the box, which is what a
        rollback or an incident actually needs to know.

        Same tmp+`mv -f` technique as store_build_hash, for the same
        www-data-ownership reason.
        """
        if not value:
            return True
        write_cmd = _state_file_write_cmd('image-source', value)
        try:
            return run_ssh_command_with_output(
                write_cmd, timeout_secs=30).returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False

    def store_deployed_ref(ref_value, sha_value):
        """Record WHICH ref produced the code on the box, in /etc/lager/ref,
        as ``<ref>@<sha>`` (``main@85c1b64``, ``v0.41.0@d209f02``).

        /etc/lager/version cannot answer this. It holds only a version
        *number*, and a branch whose `__version__` has not been bumped past
        the last release serializes to a string identical to the release
        tag's -- so v0.36.2 and main-thirteen-commits-later are the same
        bytes. The idempotence guard in write_box_version_file then correctly
        skips the write, and nothing on the box records that a branch was
        deployed at all. `lager hello` reports the release version, and a
        later session concludes the branch deploy never happened -- or worse,
        runs a test believing the box is on the release and gets a green
        result for unreleased code.

        A sibling file rather than a third `|` field, because four readers
        parse that file with `split('|', 1)` -- box_http_server's /status,
        the python service's _read_box_version, mcp/config.py and
        mcp/engine/bench_loader.py -- and a third field would land inside
        `updater_version` on every one of them.

        The SHA matters as much as the ref name: "main" alone is not
        reproducible once main moves.

        Best-effort, like store_image_source: nothing gates on this file, so
        a failed write warns at most. Same tmp+`mv -f` technique, for the same
        www-data-ownership reason.
        """
        if not ref_value:
            return True
        content = f'{ref_value}@{sha_value}' if sha_value else str(ref_value)
        # skip_if_identical, as the version write does: a run that changes
        # nothing must leave this file alone. Rewriting identical content moves
        # the mtime, which is the only thing that says when the ref last
        # actually changed.
        write_cmd = _state_file_write_cmd('ref', content, skip_if_identical=True)
        try:
            return run_ssh_command_with_output(
                write_cmd, timeout_secs=30).returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False

    # Step 2: Inspect box state — one SSH round-trip gathers every read-only
    # fact the rest of the flow needs (git-repo check, remote URL, layout,
    # current commit, docker-build cache inputs, udev/sudoers state, on-box
    # version file). This replaces what used to be ~11 separate
    # test/cat/git/diff/stat round-trips.
    if progress:
        progress.update("Inspecting box...")
    log('Inspecting box...')

    probe_result = run_ssh_command_with_output(_probe_shell_script())
    if probe_result.returncode != 0:
        if progress:
            progress.finish(success=False)
        log_error('Error: Could not inspect box state over SSH')
        if probe_result.stderr and probe_result.stderr.strip():
            click.echo(probe_result.stderr.strip(), err=True)
        ctx.exit(_undetermined_exit_code(check))
    facts = _parse_probe_output(probe_result.stdout)
    # USB-202 support (opt-in; see box.Dockerfile). The box's marker holds its
    # choice; --with-usb202 / --without-usb202 change it.
    _usb202 = _usb202_state(facts, with_usb202)
    with_usb202 = _usb202.flag
    usb202_was_on = _usb202.was_on
    usb202_on = _usb202.on
    usb202_change = _usb202.change
    usb202_image_lacks = _usb202.image_lacks
    usb202_detected = _usb202.detected
    if usb202_detected:
        # The bar is live here ("Inspecting box..."): a line printed over it
        # is torn in two by the next redraw.
        if progress:
            progress.pause()
        click.secho('USB-202 in use on this box (a saved net or an MCC device): '
                    'keeping its library, so this update builds on the box. '
                    'Pass --without-usb202 to leave it out.', fg='yellow', err=True)
        if progress:
            progress.resume()

    # A Mac that was never saved as one (installed from another machine, or
    # its record deleted) is still a Mac. It has no ~/box checkout, so the
    # steps below would fail it for the wrong reason. Taken from the probe
    # above, so it costs no extra connection; only an exact "Darwin" leaves
    # the Linux path.
    if facts.get('OS') == 'Darwin':
        if progress:
            progress.finish(success=True)
        click.echo(f'{ssh_host} is a Mac: updating it as a Box on a Mac.')
        from ._remote_macos import update_remote_macos
        update_remote_macos(ctx, ip=resolved_box, user=username, version=version,
                            yes=True, check=check, fork=fork)
        return

    # 2a: the box directory must be a git checkout.
    if facts.get('IS_GIT_REPO') != '1':
        if progress:
            progress.finish(success=False)
        log_error('Error: Box directory is not a git repository')
        click.echo('A deploy with rsync instead of git clone can cause this.')
        click.echo('Please re-deploy the box using the latest deployment script.')
        ctx.exit(_undetermined_exit_code(check))

    # 2b: migrate a legacy git@github.com: remote to HTTPS (open-source
    # migration). This is the one probed fact that needs a follow-up write,
    # and only on boxes deployed before the migration.
    remote_url = facts.get('REMOTE_URL', '')
    remote_migrated = False
    remote_migrate_failed = False
    if remote_url.startswith('git@github.com:'):
        https_url = remote_url.replace('git@github.com:', 'https://github.com/')
        migrate_result = run_ssh_command_with_output(
            f'git -C ~/box remote set-url origin {https_url}'
        )
        remote_migrated = migrate_result.returncode == 0
        remote_migrate_failed = not remote_migrated

    # 2c: a `~/box/box/` subdirectory is a sparse-checkout artifact that must
    # be flattened after the git ops below. The flat layout (no box/ subdir)
    # is the healthy post-update state, not a broken one — only set
    # needs_flatten when there is actually a `~/box/box/` to flatten.
    needs_flatten = facts.get('HAS_BOX_SUBDIR') == '1'

    # Verbose: print the gathered state as one block instead of the dozen
    # "Checking X... OK" lines this used to emit.
    if verbose:
        click.echo('  Repository:    OK (git checkout)')
        if remote_migrated:
            click.echo('  Remote URL:    migrated SSH -> HTTPS')
        elif remote_migrate_failed:
            click.echo('  Remote URL:    WARNING did not migrate to HTTPS')
        click.echo(f'  Layout:        {"box/ subdir (will flatten)" if needs_flatten else "flat"}')
        click.echo(f'  Current:       {facts.get("GIT_LOG", "").strip() or "(unknown)"}')
        click.echo(f'  udev rules:    {_udev_state(facts)}')
        _mp_state = _modprobe_state(facts)
        _usbtmc = 'loaded (will try to unload)' if facts.get('USBTMC_LOADED') == '1' else 'not loaded'
        click.echo(f'  modprobe.d:    {_mp_state} (usbtmc {_usbtmc})')
        _owner = facts.get('SUDOERS_OWNER', '')
        if _owner in ('NOTFOUND', 'UNKNOWN', ''):
            _sudoers_state = 'not present'
        elif _owner == '0':
            _sudoers_state = 'OK (root-owned)'
        else:
            _sudoers_state = f'fix needed (owned by uid {_owner})'
        click.echo(f'  sudoers:       {_sudoers_state}')
        click.echo(f'  box-config:    {"OK" if facts.get("BOXCFG_SUDOERS_OK") == "1" else "needs bootstrap"}')
        _host_cli_v = facts.get('HOST_CLI_VERSION', '').strip()
        if host_python_supported(facts) is False:
            _host_cli_state = (
                f'unsupported (host python3 {facts.get("HOST_PY_VERSION", "").strip()} too old)'
            )
        elif _host_cli_v:
            _host_cli_state = _host_cli_v
        elif facts.get('HOST_VENV_DIR') == '1':
            _host_cli_state = 'venv broken (will reinstall)'
        else:
            _host_cli_state = 'not installed'
        click.echo(f'  Host CLI:      {_host_cli_state}')

    def _host_runner(_ip, cmd):
        res = run_ssh_command_with_output(cmd, timeout_secs=600)
        return res.returncode, res.stdout or '', res.stderr or ''

    # Step 2d: host CA certificates. Before Step 3, so the git fetch and the
    # GHCR pull verify TLS against the upgraded store. Needs the box-config
    # apt-get grant: a box without it yet gets the grant in Step 7 and the
    # upgrade in Step 7c. `--check` changes nothing on the box.
    ca_upgraded = False

    def _run_host_ca_step():
        if progress:
            progress.update("Upgrading host CA certificates...")
        log('Upgrading host CA certificates...', nl=False)
        status, color, warning = _host_ca_step(ssh_host, username, _host_runner)
        log_status(status, color)
        if warning:
            click.secho(warning, fg='yellow', err=True)

    if not check and facts.get('BOXCFG_SUDOERS_OK') == '1':
        _run_host_ca_step()
        ca_upgraded = True

    # Step 3: Fetch from origin and measure box-vs-target divergence — one call.
    if progress:
        progress.update("Fetching updates...")
    log(f'Fetching {git_ref}...', nl=False)

    # `git fetch` then `git rev-list` in a single round-trip; see
    # :func:`_fetch_shell_script` for what each piece does, and why the
    # fetch is forced.
    fetch_script = _fetch_shell_script(fetch_ref, git_ref, source=fork_source)
    # Retry the fetch on *transient* failures only. Boxes on flaky links (e.g.
    # WiFi with a slow/intermittent resolver) hit sporadic DNS-resolution or
    # connection timeouts on `git fetch` that clear on a retry seconds later;
    # without this a single blip aborts the whole update. Auth failures and
    # "branch not found" are NOT transient, so we don't retry those — retrying
    # can't fix them and would just delay the real error.
    _FETCH_MAX_ATTEMPTS = 3          # 1 initial try + 2 retries
    _FETCH_BACKOFF_SECS = (3, 6)     # waited before retry 1 and retry 2
    _TRANSIENT_FETCH_SIGNS = (
        'could not resolve host',
        'name or service not known',
        'connection timed out',
        'timed out',
        'temporary failure in name resolution',
    )

    def _parse_fetch_result(result):
        """Pull (rc, stderr, revlist) out of one fetch round-trip's output."""
        lines = []
        rc = None
        revlist = ''
        for line in result.stdout.splitlines():
            if rc is None:
                if line.startswith('LAGER_FETCH_RC='):
                    try:
                        rc = int(line.split('=', 1)[1])
                    except ValueError:
                        rc = -1
                else:
                    lines.append(line)
            elif line.strip():
                revlist = line.strip()
        stderr = '\n'.join(lines).strip()
        # `rc is None` means the marker never arrived — SSH transport itself
        # failed (or died mid-command), not git. Fold the SSH stderr in so the
        # classifier can still reason about it.
        if rc is None:
            stderr = (stderr + '\n' + (result.stderr or '')).strip()
        return rc, stderr, revlist

    fetch_rc = None
    fetch_stderr = ''
    revlist_count_str = ''
    for _attempt in range(_FETCH_MAX_ATTEMPTS):
        result = run_ssh_command_with_output(fetch_script)
        fetch_rc, fetch_stderr, revlist_count_str = _parse_fetch_result(result)
        if fetch_rc == 0:
            break
        # Only retry when the failure looks transient and attempts remain.
        _is_transient = any(s in fetch_stderr.lower() for s in _TRANSIENT_FETCH_SIGNS)
        if not _is_transient or _attempt == _FETCH_MAX_ATTEMPTS - 1:
            break
        _delay = _FETCH_BACKOFF_SECS[_attempt]
        if verbose:
            click.secho(f' transient network error, retrying in {_delay}s...', fg='yellow')
        elif progress:
            progress.update(f"Fetch retry in {_delay}s...")
        time.sleep(_delay)

    if fetch_rc != 0:
        if progress:
            progress.finish(success=False)
        log_status('FAILED', 'red')
        stderr = fetch_stderr
        # Distinguish between different fetch error types
        if "Could not resolve host" in stderr or "Name or service not known" in stderr:
            log_error('Error: Could not resolve GitHub hostname')
            click.secho("The box cannot reach github.com.", err=True)
            click.secho("Possible causes:", err=True)
            click.secho("  - No internet connection on the box", err=True)
            click.secho("  - DNS resolution failure", err=True)
            click.secho("  - Firewall blocking outbound connections", err=True)
        elif fork and _fork_unreachable(stderr):
            log_error(f'Error: Could not read the fork {fork}')
            click.secho(
                f'GitHub refused {fork_source}. The fork must exist and be public: '
                'the box fetches it anonymously over HTTPS.',
                err=True,
            )
            click.secho(f'Check it opens in a browser: https://github.com/{fork}', err=True)
        elif fork and _fork_ref_missing(stderr):
            log_error(f"Error: Version '{target_version}' not found on the fork {fork}")
            if _COMMIT_SHA_RE.match(target_version):
                click.secho(
                    f"'{target_version}' is a commit, and {fork} did not serve it. "
                    'It must be reachable from a branch or tag pushed to the fork.',
                    err=True,
                )
            else:
                click.secho(
                    f"Push it to the fork first, then check: "
                    f'https://github.com/{fork}/tree/{target_version}',
                    err=True,
                )
        elif "Permission denied" in stderr or "Authentication failed" in stderr:
            log_error('Error: GitHub authentication failed')
            click.secho("The box did not authenticate with GitHub.", err=True)
            click.secho("The remote URL can still use SSH (git@github.com:...).", err=True)
            click.secho("Fix by switching to HTTPS:", err=True)
            click.secho("  ssh lagerdata@[BOX_NAME] 'cd ~/box && git remote set-url origin https://github.com/lagerdata/lager.git'", err=True)
        elif "not found" in stderr.lower() or "couldn't find remote ref" in stderr.lower():
            log_error(f"Error: Version '{target_version}' not found on remote")
            if _COMMIT_SHA_RE.match(target_version):
                # A SHA fails here for a different reason than a mistyped branch:
                # the ref exists or it does not, but a commit has to be REACHABLE
                # from some branch or tag on origin. A commit that only ever lived
                # in a pull-request ref, or was force-pushed away, is gone as far
                # as the box is concerned -- and saying "not a tag or branch"
                # would send the reader looking in the wrong place.
                click.secho(
                    f"'{target_version}' is a commit, and the box did not fetch it.",
                    err=True,
                )
                click.secho(
                    "The commit must be reachable from a branch or tag on "
                    "lagerdata/lager. A commit that exists only in a pull-request "
                    "ref, or that a force-push removed, cannot be deployed.",
                    err=True,
                )
                click.secho(
                    "Check it is on a branch: "
                    f"https://github.com/lagerdata/lager/commit/{target_version}",
                    err=True,
                )
            else:
                click.secho(f"'{target_version}' does not exist on GitHub as a tag or branch.", err=True)
                if version_defaulted:
                    click.secho(
                        f"{target_version} is this CLI's own version, used because "
                        "--version was not given. Pass --version with a published "
                        "tag, or --version main.",
                        err=True,
                    )
                click.secho("Release versions are tags (e.g. v0.21.3): https://github.com/lagerdata/lager/tags", err=True)
                click.secho("Branches (main, staging, ...): https://github.com/lagerdata/lager/branches", err=True)
        elif "Connection refused" in stderr:
            log_error('Error: Connection to GitHub refused')
            click.secho("GitHub refuses connections.", err=True)
            click.secho("This can be a temporary issue. Try again later.", err=True)
        elif "timed out" in stderr.lower() or "Connection timed out" in stderr:
            log_error('Error: Connection to GitHub timed out')
            click.secho("The box did not connect to GitHub within the timeout period.", err=True)
            click.secho("Check the box's network connectivity.", err=True)
        else:
            log_error('Error: Failed to fetch updates from GitHub')
            if stderr:
                click.secho(f"Git error: {stderr}", err=True)
        ctx.exit(_undetermined_exit_code(check))

    # Parse "<ahead>\t<behind>" from the rev-list line. Only trust an
    # "already up to date" fast-path when rev-list produced two integers;
    # otherwise stay conservative and let the rebuild run. A pull is needed
    # whenever the box diverges in either direction — forward (behind>0) or
    # backward (ahead>0, i.e. rollback to an older ref).
    needs_pull = False
    git_sync_confirmed = False
    commits_ahead = None
    commits_behind = None
    if revlist_count_str:
        parts = revlist_count_str.split()
        if len(parts) == 2:
            try:
                commits_ahead = int(parts[0])
                commits_behind = int(parts[1])
            except ValueError:
                commits_ahead = None
                commits_behind = None
    if commits_ahead is not None and commits_behind is not None:
        git_sync_confirmed = True
        needs_pull = commits_ahead > 0 or commits_behind > 0
    is_rollback = bool(commits_ahead) and not commits_behind

    if not git_sync_confirmed:
        log_status('fetched (update state unknown)', 'yellow')
    elif not needs_pull:
        log_status('already up to date', 'green')
    elif is_rollback:
        log_status(f'rolling back {commits_ahead} commit(s)', 'yellow')
    elif commits_ahead == 0:
        log_status(f'{commits_behind} new commit(s)', 'green')
    else:
        log_status(f'switching ({commits_ahead} ahead, {commits_behind} behind)', 'yellow')

    # A defaulted target never rolls a box back. The box being ahead of this
    # CLI's release means it is on a newer release or on a branch, and in
    # neither case did anyone ask for it to go backwards -- `--yes` would
    # otherwise let a bare `lager update` in a script downgrade it silently.
    # Nothing to do by default is "in sync" for --check too, hence exit 0.
    if is_rollback and version_defaulted:
        if progress:
            progress.finish(success=True)
        click.echo()
        click.secho(
            f'{box_name} is {commits_ahead} commit(s) ahead of {target_version}, '
            'the release that matches this CLI. Leaving it where it is.',
            fg='yellow',
        )
        click.echo('To move it to that release:  '
                   f'lager update --box {box_name} --version {target_version}')
        # Name the ref the box is actually on, so the hint is not `main` for a
        # box on a feature branch. One extra read, on this path only.
        on_ref = _read_deployed_ref_name(run_ssh_command_with_output)
        if ':' in on_ref:
            # A --fork deploy records <owner>/<repo>:<ref>.
            _on_fork, _, _on_fork_ref = on_ref.partition(':')
            click.echo(f'The box is on {_on_fork_ref} from the fork {_on_fork}. To stay on it:  '
                       f'lager update --box {box_name} --fork {_on_fork} --version {_on_fork_ref}')
        elif looks_like_release_tag(on_ref):
            click.echo(f'The box is on {on_ref}. To keep newer releases, upgrade '
                       'the CLI first: pip install --upgrade lager-cli')
        elif on_ref and not _COMMIT_SHA_RE.match(on_ref):
            click.echo(f'To update it along {on_ref}:  '
                       f'lager update --box {box_name} --version {on_ref}')
        else:
            click.echo('To update it along main:  '
                       f'lager update --box {box_name} --version main')
        ctx.exit(0)

    # Rollback is destructive in the sense that it rewrites the on-box git
    # tree backward, so confirm explicitly when not in --yes / --check mode.
    # The earlier generic "update the box code and restart services" prompt
    # fired before we knew direction, so this second confirm catches typo'd
    # `--version` arguments that would silently downgrade a box.
    if is_rollback and not yes and not check:
        if progress:
            progress.pause()
        click.echo()
        if not click.confirm(
            f'This will ROLL BACK {box_name} by {commits_ahead} commit(s) to {git_ref}. Continue?',
            default=False,
        ):
            click.secho('Update cancelled.', fg='yellow')
            ctx.exit(0)
        if progress:
            progress.resume()

    # --check / dry-run: report what would happen and exit. Must run before
    # any mutation (no git checkout, no udev install, no docker stop).
    # Exit codes:
    #   0 — already in sync, nothing to do
    #   1 — would update (code, deps, or a stopped container to bring back up)
    #   2 — could not determine state (network error, etc.)
    if check:
        if progress:
            progress.finish(success=True)
        click.echo()

        current_version_raw = facts.get('ETC_VERSION', '').strip()
        current_box_version = current_version_raw.split('|', 1)[0] if current_version_raw else '(unknown)'

        # --check does no git pull. Hash the *target* ref's Dockerfile when a
        # pull is pending so a forward jump (e.g. 0.31 → main) that changes
        # the image recipe is not misreported as "~90s (cached)" from the
        # pre-pull working tree matching /etc/lager/build-hash.
        _check_working_hash = facts.get('BUILD_HASH_NEW', '')
        _check_stored_hash = facts.get('BUILD_HASH_STORED', '')
        _check_target_hash = ''
        if needs_pull and git_sync_confirmed:
            _check_target_hash = _read_build_hash_at_ref(
                run_ssh_command_with_output, git_ref,
            )
            # The daemon sources, udev rules and modprobe.d blacklist the
            # update will act on are the target's, not the pre-fetch tree's
            # the probe read. Read them at the fetched ref (no checkout).
            _read_target_ref_facts(run_ssh_command_with_output, git_ref, facts)
            if verbose:
                click.echo(f'  udev rules:    {_udev_state(facts)} (at {git_ref})')
                click.echo(f'  modprobe.d:    {_modprobe_state(facts)} (at {git_ref})')
        # The preview itself is rendered further down, once `needs_flatten`
        # and the container/deploy facts are in hand -- see `_deps_preview`.
        container_down = facts.get('LAGER_RUNNING', '') == '0'


        if not git_sync_confirmed:
            click.secho('The update state is unknown: git rev-list failed.', fg='red', err=True)
            ctx.exit(2)

        # Only worth a look when everything else reads clean — any other
        # divergence already forces the rebuild that would fix it. (Local
        # import: a later `import re` in this function makes `re` local to
        # the whole function, so the module-level binding is shadowed here.)
        # The tree version doubles as the host-CLI compare target below, so
        # it is read whenever code is in sync, not only when the container
        # is also up.
        deploy_stale = False
        _tree_v = ''
        code_in_sync = commits_behind == 0 and commits_ahead == 0
        if code_in_sync:
            import re
            _vp = re.match(r'^v?(\d+\.\d+\.\d+)$', release_version)
            _tree_v = _vp.group(1) if _vp else _read_box_source_version(run_ssh_command_with_output)
            if not container_down:
                deploy_stale = _deployed_version_stale(_tree_v, current_version_raw)

        if commits_behind == 0 and commits_ahead == 0:
            code_status = 'in sync'
        elif is_rollback:
            code_status = f'will roll back ({commits_ahead} commit(s) ahead of {git_ref})'
        elif commits_ahead == 0:
            code_status = f'will update ({commits_behind} commit(s) behind {git_ref})'
        else:
            code_status = (
                f'will switch ({commits_ahead} ahead / {commits_behind} behind {git_ref})'
            )

        deps_status, deps_rebuild_certain, deps_unmeasured = _deps_preview(
            _check_working_hash, _check_stored_hash,
            force=force,
            needs_flatten=needs_flatten,
            is_rollback=is_rollback,
            commits_ahead=commits_ahead or 0,
            target_hash=_check_target_hash,
            needs_pull=needs_pull,
        )

        # A GHCR pull only ever displaces a FRESH build. It is ~1 GB, so
        # against the ~90s cached-build branches it is a coin flip at best and
        # a loss on a slow link — quoting it there would replace an honest
        # estimate with an optimistic one. Only offered where the alternative
        # is the cold-build path, and only when a pull will actually be attempted.
        _pull_est = None
        if not (force or no_pull or usb202_on) and _box_image_pull_enabled(pull):
            if _box_image_ref_for_version(target_version):
                _pull_est = '~2 min (pull ~1 GB, or ~11 min if it misses)'

        if force:
            container_status = 'will restart (forced clean rebuild)'
            est = '~11 min (fresh build)'
        elif container_down:
            # Code may be fully in sync, but there is nothing serving it — a
            # previous update likely failed after removing the containers.
            container_status = 'NOT RUNNING (will rebuild and restart)'
            if deps_rebuild_certain:
                est = _pull_est or '~11 min (fresh build possible)'
            else:
                est = '~90s (cached build)'
        elif deploy_stale:
            # In sync and running, but the container was deployed from an
            # older version — a prior update pulled and stopped before the
            # rebuild.
            container_status = 'running a STALE build (will rebuild and restart)'
            est = '~90s (cached build)'
        elif usb202_change and commits_behind == 0 and commits_ahead == 0 \
                and not deps_rebuild_certain:
            # Code in sync, but the image must gain or lose the USB-202
            # library: one late layer rebuilds (about 3 min to add, under a
            # minute to drop) and the container restarts on the new image.
            container_status = 'will restart (image rebuild for USB-202)'
            est = '~3 min (build)' if usb202_on else '~1 min (build)'
        elif commits_behind == 0 and commits_ahead == 0 and not deps_rebuild_certain:
            container_status = 'no restart needed'
            est = '~5s'
        elif deps_rebuild_certain or is_rollback or commits_ahead > 0:
            # ~11 min is the measured cold build (9m 54s to 11m 06s on four
            # runs); the earlier, lower figure came from a box with a warm cache.
            # Rollback / branch-switch likely flips at least some COPY layers
            # in the Dockerfile cache; assume a real build. An unmeasured hash
            # lands here too — over-estimating a cached build costs the
            # operator nothing, while under-estimating a fresh one is how
            # "~90s" preceded ten minutes of waiting. Deliberately kept as a
            # floor even when a measured `target_hash` cleared
            # `rebuild_certain`: the digest proves the build *inputs* match,
            # not that Docker still holds the layers built from them — a
            # `docker builder prune` between updates rebuilds everything with
            # the digest unchanged.
            container_status = 'will restart'
            est = _pull_est or '~11 min (fresh build possible)'
        else:
            container_status = 'will restart'
            est = '~90s (cached build)'

        # Oscilloscope daemon. With no pull pending the probe's hash is the
        # current one; with a pull pending `_read_target_ref_facts` above
        # replaced it with the hash at the target ref, which is what the
        # update's start_box.sh will compute after the checkout.
        _daemon_check, _daemon_check_reason = _daemon_needs_build(
            facts, force=force)

        # Host CLI (~/.lager_venv; see _host_cli). Any pending rebuild
        # reinstalls it as a matter of course; otherwise compare versions
        # from the probe facts — no extra round trip.
        _rebuild_pending = (
            force or not code_in_sync or deps_rebuild_certain
            or container_down or deploy_stale or _daemon_check
        )
        host_cli_status, host_cli_will_change = host_cli_check_status(
            facts, _tree_v, not _rebuild_pending
        )
        if host_cli_will_change and not _rebuild_pending:
            est = '~1 min (host CLI only)'

        click.secho('Update preview', fg='blue', bold=True)
        click.echo(f'  Box:        {box_name} ({resolved_box})')
        click.echo(f'  Current:    {current_box_version}')
        click.echo(f'  Target:     {target_version}')
        click.echo(f'  Code:       {code_status}')
        click.echo(f'  Deps:       {deps_status}')
        click.echo(f'  Container:  {container_status}')
        click.echo(f'  Host CLI:   {host_cli_status}')
        # Only mentioned when it has something to say: most boxes have no
        # PicoScope, and a permanent "Scope daemon: n/a" line would be noise.
        _sdk_install = _picotech_sdk_wanted(facts, skip_picoscope=skip_picoscope)
        _scope_warning = None if _sdk_install else _scope_sdk_warning(facts)
        if _sdk_install:
            click.echo('  PicoTech SDK: will install '
                       f'(no headers in {_DAEMON_SDK_INCLUDE})')
        if _daemon_check or _sdk_install:
            _reason = ('PicoTech SDK installed' if _sdk_install and not _daemon_check
                       else _daemon_check_reason)
            click.echo(f'  Scope daemon: will rebuild ({_reason})')
        elif _scope_warning:
            click.secho(f'  Scope daemon: {_scope_warning}', fg='yellow')
        if usb202_on or usb202_change:
            if usb202_image_lacks and usb202_on == usb202_was_on:
                _usb202_note = ' (the image lacks it, rebuilds the image)'
            elif usb202_detected:
                _usb202_note = ' (in use on this box, rebuilds the image)'
            elif usb202_change:
                _usb202_note = ' (will change, rebuilds the image)'
            else:
                _usb202_note = ''
            click.echo(f'  USB-202:    {"on" if usb202_on else "off"}{_usb202_note}')
        click.echo(f'  Estimated:  {est}')
        click.echo()

        will_change = (
            usb202_change
            or force or commits_behind != 0 or commits_ahead != 0
            or deps_rebuild_certain or container_down or deploy_stale
            or host_cli_will_change or _daemon_check or _sdk_install
        )
        if will_change:
            click.echo('Run without --check to apply.')
            ctx.exit(1)
        click.echo('Nothing to do.')
        ctx.exit(0)

    if needs_pull:
        # Step 4: Update the git repo — sparse-checkout fixups, checkout, and
        # reset all chained into a single SSH call.
        if progress:
            progress.update("Rolling back..." if is_rollback else "Pulling updates...")
        log(f'{"Rolling back to" if is_rollback else "Pulling"} {git_ref}...', nl=False)

        result = run_ssh_command_with_output(
            _pull_shell_script(target_version, git_ref, detach=bool(fork))
        )
        if result.returncode != 0:
            if progress:
                progress.finish(success=False)
            log_status('FAILED', 'red')
            log_error(f'Error: Failed to update box code to {target_version}')
            for stream in (result.stderr, result.stdout):
                if stream and stream.strip():
                    click.echo(stream.strip(), err=True)
            ctx.exit(1)
        log_status('OK', 'green')

        # `git reset --hard` prints "HEAD is now at <hash> <subject>" — reuse
        # that line instead of a separate `git log` round-trip.
        if verbose:
            for line in result.stdout.splitlines():
                if line.startswith('HEAD is now at'):
                    click.echo(f'  New version:   {line[len("HEAD is now at "):].strip()}')
                    break
        needs_flatten = True  # After a pull, always flatten.
    else:
        if progress:
            progress.update("Already up to date")

    # Flatten the sparse-checkout layout (box/ -> root) when needed. The move
    # is best-effort (the box may already be flat), but the post-flatten verify
    # is fatal: a silently-failed flatten used to let the docker build proceed
    # against missing files — an image that passed `docker ps` but failed at
    # runtime, one of the documented "had to run update 3 times" modes. The
    # `{ ...; true; }` keeps a failure non-fatal so the verify always runs
    # and is what actually decides. Flatten + verify share one SSH call.
    if needs_flatten:
        if progress:
            progress.update("Flattening structure...")
        log('Flattening layout...', nl=False)
        flatten_script = (
            _flatten_shell_cmd() + ' && '
            'test -f ~/box/lager/box_http_server.py && '
            'test -f ~/box/lager/docker/box.Dockerfile'
        )
        result = run_ssh_command_with_output(flatten_script)
        if result.returncode != 0:
            if progress:
                progress.finish(success=False)
            log_status('FAILED', 'red')
            log_error('Error: Source files missing after flatten step')
            click.echo('Expected ~/box/lager/box_http_server.py and ~/box/lager/docker/box.Dockerfile.', err=True)
            click.echo('The sparse-checkout layout on the box is inconsistent; try a fresh `lager install`.', err=True)
            ctx.exit(1)
        log_status('OK', 'green')

    # Docker-build cache state. The upfront probe measured the *pre-pull*
    # tree; if code actually changed we recompute the new hash against the
    # freshly pulled Dockerfile/requirements (one round-trip). When nothing
    # was pulled or flattened the probe's value is still accurate, so skip it.
    # `stored_build_hash` never changes mid-run, so the probe's value always
    # stands. This decides `must_wipe_image` and feeds the early-exit below.
    stored_build_hash = facts.get('BUILD_HASH_STORED', '')
    if needs_pull or needs_flatten:
        new_build_hash = _read_build_hash(run_ssh_command_with_output)
    else:
        new_build_hash = facts.get('BUILD_HASH_NEW', '')
    hash_mismatch = _build_hash_mismatch(new_build_hash, stored_build_hash)
    # `--force` requests a clean rebuild: wipe the cached image and the
    # cargo/npm volumes so a prior failed/partial run can't leave a stale layer
    # or half-installed toolchain behind on the retry.
    must_wipe_image = hash_mismatch or force

    # Same recompute for the daemon's Rust tree: the probe measured it before
    # the pull, so a Rust change would otherwise be invisible on the very run
    # that pulled it. Note this deliberately does NOT feed `must_wipe_image`
    # — see _DAEMON_SOURCE_DIR.
    if needs_pull or needs_flatten:
        facts['DAEMON_SOURCE_HASH'] = _read_daemon_hash(
            run_ssh_command_with_output)
    daemon_build_wanted, daemon_reason = _daemon_needs_build(
        facts, force=force)
    if verbose:
        click.secho(
            f'  Scope daemon: {"will rebuild" if daemon_build_wanted else "skip"}'
            f' ({daemon_reason})', fg='cyan')

    # Privileged box-state operations (udev rules, modprobe blacklist,
    # sudoers-owner fix, box-config sudoers bootstrap) are COLLECTED here and
    # applied together in a single interactive `ssh -t` session further down.
    # Each is a no-op on a correctly-provisioned box (the probe already told us
    # what's in sync); when one IS needed and the box lacks the passwordless
    # sudoers grant, batching them means the sudo password is requested at most
    # once per run instead of once per step (each used to open its own `ssh -t`
    # session, and sudo's per-tty credential cache doesn't carry across them).
    # A run that needs no privileged work never opens the session -> 0 prompts.
    # Per-run unique results path: a static /tmp name could be left behind by a
    # crashed run (or another user) and, since /tmp is sticky, our `rm -f` then
    # fails and the append is denied — making every job misreport as FAILED. A
    # uuid suffix also avoids the predictable-path risk on a shared box.
    _priv_results_path = f'/tmp/lager_priv_results_{uuid.uuid4().hex}'
    priv_jobs = []  # each: {'name': str, 'snippet': shell str, 'render': fn(ok)}

    def enqueue_priv(name, snippet, render):
        priv_jobs.append({'name': name, 'snippet': snippet, 'render': render})

    # Step 5: udev rules.
    #
    # The probe located the source dir and diffed its 99-instrument.rules
    # against the installed copy -- but it ran BEFORE the git pull, so both of
    # those facts describe the PREVIOUS checkout. When an update is what brings
    # a new rule in, the pre-pull diff says "in sync" (correctly, about the old
    # tree), the step reports OK, and the new rule is never installed.
    #
    # That is not hypothetical: a box updated from main onto a branch carrying
    # the LabJack U3 rule reported "OK (already current)" and left the U3
    # unopenable, because /etc matched the pre-pull source byte for byte. The
    # modprobe step below has a re-check for the narrower "source dir appeared"
    # case; this is the same idea applied to the file's CONTENT, which is what
    # actually changes on an upgrade.
    #
    # Re-derive both facts post-pull/flatten before deciding anything.
    _udev_recheck = run_ssh_command_with_output(
        'if [ -d ~/box/udev_rules ]; then _up=~/box/udev_rules; '
        'elif [ -d ~/box/box/udev_rules ]; then _up=~/box/box/udev_rules; '
        'else _up=""; fi; '
        'echo "PATH=$_up"; '
        'if [ -n "$_up" ] && [ -f "$_up/99-instrument.rules" ]; then '
        '  echo "RULES=1"; '
        '  if diff -q "$_up/99-instrument.rules" '
        '       /etc/udev/rules.d/99-instrument.rules >/dev/null 2>&1; then '
        '    echo "SYNC=1"; else echo "SYNC=0"; fi; '
        'else echo "RULES=0"; echo "SYNC=0"; fi'
    )
    for _line in (_udev_recheck.stdout or '').splitlines():
        _line = _line.strip()
        if _line.startswith('PATH='):
            facts['UDEV_SRC_PATH'] = _line[5:]
        elif _line.startswith('RULES='):
            facts['UDEV_SRC_RULES'] = _line[6:]
        elif _line.startswith('SYNC='):
            facts['UDEV_IN_SYNC'] = _line[5:]

    if progress:
        progress.update("Checking udev rules...")
    log('Checking udev rules...', nl=False)

    udev_src_path = facts.get('UDEV_SRC_PATH', '')
    if not udev_src_path:
        log_status('SKIPPED (source dir missing)', 'yellow')
        if verbose:
            click.echo('  The udev_rules directory is not in the sparse checkout.', err=True)
    elif facts.get('UDEV_SRC_RULES') != '1':
        log_status('SKIPPED (rules file missing)', 'yellow')
        if verbose:
            click.echo(f'  {udev_src_path}/99-instrument.rules not found.', err=True)
    elif facts.get('UDEV_IN_SYNC') == '1':
        log_status('OK (already current)', 'green')
    else:
        log_status('update needed', 'yellow')

        # The `&&` chain means a non-zero exit already implies one of the
        # sudo steps failed, so no separate post-install verify is needed.
        # The "lager" group is what the instrument rules grant device access
        # to (GROUP="lager"); the getent guard keeps the groupadd off the
        # common path so provisioned boxes stay within the passwordless
        # sudoers grant and see no password prompt.
        # The `&&` chain means a non-zero exit already implies one of the
        # sudo steps failed, so no separate post-install verify is needed.
        # The "lager" group is what the instrument rules grant device access
        # to (GROUP="lager"); the getent guard keeps the groupadd off the
        # common path so provisioned boxes stay within the passwordless
        # sudoers grant. Queued for the single privileged session below.
        install_cmd = (
            f'cp {udev_src_path}/99-instrument.rules /tmp/ && '
            '{ getent group lager >/dev/null || sudo /usr/sbin/groupadd lager; } && '
            'sudo /bin/cp /tmp/99-instrument.rules /etc/udev/rules.d/ && '
            'sudo /bin/chmod 644 /etc/udev/rules.d/99-instrument.rules && '
            'sudo /usr/bin/udevadm control --reload-rules && '
            'sudo /usr/bin/udevadm trigger && '
            'sudo /bin/rm -f /tmp/99-instrument.rules'
        )

        def _render_udev(ok, _src=udev_src_path):
            log('Installing udev rules...', nl=False)
            if ok:
                log_status('OK', 'green')
            else:
                log_status('FAILED', 'red')
                if verbose:
                    click.echo('  The udev rules did not install — likely a sudoers permission issue.', err=True)
                    click.echo(f'  Manual fix: ssh {ssh_host}, then:', err=True)
                    click.echo('    sudo groupadd -f lager', err=True)
                    click.echo(f'    sudo cp {_src}/99-instrument.rules /etc/udev/rules.d/', err=True)
                    click.echo('    sudo udevadm control --reload-rules && sudo udevadm trigger', err=True)

        enqueue_priv('udev', install_cmd, _render_udev)

    # Step 5b: modprobe.d blacklists (0.20.0+: usbtmc blacklist for USB-TMC
    # instrument drivers). Same shape as the udev step above — probe diffed
    # the source vs installed; only touch the box when an install is needed.
    # After install, try `modprobe -r usbtmc`; if a USB-TMC instrument is in
    # use the unload fails with EBUSY and we note that a reboot is required.
    if progress:
        progress.update("Checking modprobe.d blacklists...")
    log('Checking modprobe.d blacklists...', nl=False)

    # Every modprobe.d fact the probe gathered describes the PREVIOUS checkout,
    # because the probe ran before the pull. Two cases hide in that, and only
    # the narrower one used to be handled: the source dir first appearing
    # (re-detected), and the blacklist file's CONTENT changing in the very
    # release being installed (missed). In the second case the pre-pull diff
    # says "in sync" -- truthfully, about the old tree -- this step reports
    # `OK (already current)`, and the new blacklist never reaches
    # /etc/modprobe.d. It lands on the next update instead, one release late.
    #
    # That is the defect the udev step above was fixed for. This is the same
    # fix: re-derive every fact post-pull/flatten, unconditionally, and in one
    # round trip rather than the four the old re-detect path used.
    _mp_recheck = run_ssh_command_with_output(_modprobe_recheck_shell_cmd())
    _apply_modprobe_recheck(_mp_recheck.stdout, facts)
    mp_src_path = facts.get('MODPROBE_SRC_PATH', '')

    if not mp_src_path:
        log_status('SKIPPED (source dir missing)', 'yellow')
        if verbose:
            click.echo('  The modprobe_d directory is not in the sparse checkout.', err=True)
    elif facts.get('MODPROBE_SRC_CONFS') != '1':
        log_status('SKIPPED (blacklist file missing)', 'yellow')
        if verbose:
            click.echo(f'  {mp_src_path}/blacklist-usbtmc.conf not found.', err=True)
    elif facts.get('MODPROBE_IN_SYNC') == '1':
        log_status('OK (already current)', 'green')
        # Even if the file is in sync, the kernel module may still be loaded
        # from before the blacklist was installed. Try to unload silently.
        if facts.get('USBTMC_LOADED') == '1':
            run_ssh_command_with_output('sudo /sbin/modprobe -r usbtmc 2>/dev/null || true')
    else:
        log_status('update needed', 'yellow')

        # Install, then best-effort unload so the blacklist takes effect
        # without a reboot (EBUSY if a USB-TMC instrument is in use — tolerated
        # via `|| true`, so the job's success reflects the cp/chmod, not the
        # unload). Queued for the single privileged session below.
        install_cmd = (
            f'cp {mp_src_path}/blacklist-usbtmc.conf /tmp/ && '
            'sudo /bin/cp /tmp/blacklist-usbtmc.conf /etc/modprobe.d/ && '
            'sudo /bin/chmod 644 /etc/modprobe.d/blacklist-usbtmc.conf && '
            'sudo /bin/rm -f /tmp/blacklist-usbtmc.conf && '
            '{ ! lsmod | grep -q "^usbtmc" || sudo /sbin/modprobe -r usbtmc 2>/dev/null || true; }'
        )

        def _render_modprobe(ok, _src=mp_src_path):
            log('Installing modprobe.d blacklists...', nl=False)
            if ok:
                log_status('OK', 'green')
            else:
                log_status('FAILED', 'red')
                if verbose:
                    click.echo('  The modprobe.d blacklist did not install — likely a sudoers permission issue.', err=True)
                    click.echo(f'  Manual fix: ssh {ssh_host}, then:', err=True)
                    click.echo(f'    sudo cp {_src}/blacklist-usbtmc.conf /etc/modprobe.d/', err=True)
                    click.echo('    sudo modprobe -r usbtmc  # optional: takes effect immediately', err=True)

        enqueue_priv('modprobe', install_cmd, _render_modprobe)

    # Step 6: sudoers ownership. /etc/sudoers.d/lagerdata-udev must be
    # root-owned or sudo refuses it; the probe gave us the owner uid.
    if progress:
        progress.update("Checking sudoers...")
    log('Checking sudoers ownership...', nl=False)

    sudoers_owner = facts.get('SUDOERS_OWNER', '')
    if sudoers_owner in ('NOTFOUND', 'UNKNOWN', ''):
        log_status('SKIPPED (not present)', 'yellow')
    elif sudoers_owner == '0':
        log_status('OK', 'green')
    else:
        log_status(f'fixing (owned by uid {sudoers_owner})', 'yellow')

        def _render_sudoers(ok):
            log('Fixing sudoers ownership...', nl=False)
            if ok:
                log_status('OK', 'green')
            else:
                log_status('FAILED', 'red')
                if verbose:
                    click.echo('  Warning: the sudoers ownership fix failed; sudo can stop working correctly.', err=True)

        enqueue_priv(
            'sudoers_owner',
            'sudo chown root:root /etc/sudoers.d/lagerdata-udev',
            _render_sudoers,
        )

    # Step 7: passwordless sudo for `lager box-config apply`.
    #
    # `lager box-config apply` needs root on the host for apt-get install,
    # sysctl writes, and mount-path mkdir/chown — all over BatchMode SSH
    # where sudo can't prompt. The rule (built in
    # _host_ops.boxcfg_sudoers_bootstrap_cmd) grants narrow NOPASSWD for
    # exactly those operations, and must name the actual login user — it
    # previously hardcoded `lagerdata`, so on boxes with a different login
    # user the grant never matched. The probe ran the
    # functional check (marker file present + `sudo -n apt-get` actually
    # works) as that user, so wrong-user boxes come back negative and
    # re-bootstrap here with the corrected rule. Runs on every update so
    # existing boxes gradually pick up the rule; idempotent.
    #
    # What a marker bump costs, before you reach for one: it makes every
    # already-provisioned box come back negative here exactly once, and that
    # rewrite needs an interactive sudo password — `sudo tee` into
    # /etc/sudoers.d/ matches no NOPASSWD grant Lager installs. On a box
    # updated by a script with no tty it cannot succeed at all: the step fails
    # (non-fatal, the old file and its grants survive intact) and retries on
    # every subsequent run. A bump is the only way a content change reaches a
    # provisioned box, so it is right for a rule-line change and wrong for a
    # comment — the ownership banner deliberately did not get one. Say so in
    # the changelog when you do bump.
    if progress:
        progress.update("Checking box-config sudoers...")
    log('Checking box-config sudoers...', nl=False)

    if facts.get('BOXCFG_SUDOERS_OK') == '1':
        log_status('OK', 'green')
    elif not is_valid_unix_username(username):
        # The username lands inside a root-owned sudoers file; refuse to
        # interpolate anything that isn't a plain unix username.
        log_status('SKIPPED (unusual username)', 'yellow')
        if verbose:
            click.echo(
                f'  Username {username!r} is not a plain unix username; '
                '`lager box-config apply` will need manual sudoers setup.',
                err=True,
            )
    else:
        log_status('needs bootstrap', 'yellow')

        boxcfg_sudoers_cmd = boxcfg_sudoers_bootstrap_cmd(username)

        def _render_boxcfg(ok):
            log('Installing box-config sudoers...', nl=False)
            if not ok:
                log_status('FAILED', 'yellow')
                if verbose:
                    click.echo(
                        '  Warning: the box-config sudoers rule did not install. '
                        '`lager box-config apply` will need manual sudoers setup on this box.',
                        err=True,
                    )
                return
            # `sudo tee` succeeds even if the sudoers content is malformed,
            # so this functional re-check is genuinely needed (unlike the
            # udev path above, where the `&&` chain is self-verifying).
            boxcfg_verify = run_ssh_command_with_output(
                "sudo -n DEBIAN_FRONTEND=noninteractive apt-get --version >/dev/null 2>&1"
            )
            if boxcfg_verify.returncode == 0:
                log_status('OK', 'green')
            else:
                log_status('installed but not verified', 'yellow')
                if verbose:
                    click.echo(
                        '  Warning: rule installed but `sudo -n apt-get` still requires a password. '
                        'Check /etc/sudoers.d/lager-box-config syntax on the box.',
                        err=True,
                    )

        enqueue_priv('boxcfg', boxcfg_sudoers_cmd, _render_boxcfg)

    # Step 7b: python3-venv, the host-CLI venv prerequisite (see _host_cli).
    # Enqueued only when this run will need to CREATE a venv and can't:
    # no working host CLI (empty probe version), ensurepip absent, and a
    # host python new enough to run the CLI at all. An existing healthy
    # venv never needs ensurepip again, so the common path adds nothing.
    if (facts.get('HOST_ENSUREPIP') == '0'
            and not facts.get('HOST_CLI_VERSION', '').strip()
            and host_python_supported(facts)):
        log('Checking python3-venv (for host CLI)...', nl=False)
        log_status('install needed', 'yellow')

        def _render_venv_pkg(ok):
            log('Installing python3-venv...', nl=False)
            if ok:
                log_status('OK', 'green')
            else:
                log_status('FAILED (host CLI install will be skipped)', 'yellow')
                if verbose:
                    click.echo(
                        '  Warning: apt-get install python3-venv failed; '
                        'the host CLI cannot be installed without it.',
                        err=True,
                    )

        enqueue_priv('python3-venv', HOST_VENV_APT_CMD, _render_venv_pkg)

    # Step 7d (first half): PicoTech's apt repo, on a box with no PicoTech
    # headers, as `lager install` does. In the sudo session because writing
    # the keyring and the list needs root beyond the apt-get grant; Step 7d
    # proper installs the packages below, after the session.
    picotech_sdk_wanted = _picotech_sdk_wanted(facts, skip_picoscope=skip_picoscope)
    picotech_repo_ready = False
    if picotech_sdk_wanted:
        log('Checking PicoTech SDK...', nl=False)
        log_status(f'install needed (no headers in {_DAEMON_SDK_INCLUDE})', 'yellow')

        def _render_picotech_repo(ok):
            nonlocal picotech_repo_ready
            picotech_repo_ready = ok
            log('Adding the PicoTech apt repo...', nl=False)
            log_status('OK' if ok else 'FAILED', 'green' if ok else 'yellow')

        enqueue_priv('picotech_repo', _picotech_repo_setup_cmd(),
                     _render_picotech_repo)

    # Apply all queued privileged operations in ONE interactive `ssh -t`
    # session, so the sudo password (on a box without the passwordless grant)
    # is requested at most once for the whole run. We can't read the interactive
    # session's stdout (it streams to the terminal so the prompt is visible), so
    # each job records `<name>=OK|FAIL` to a results file that we read back over
    # the normal captured channel and hand to each job's render() for the same
    # per-step status output as before. A box that needs nothing skips this
    # entirely and never prompts.
    if priv_jobs:
        wrapped = [f'rm -f {_priv_results_path}']
        for job in priv_jobs:
            # Subshell so one job's failure doesn't abort the rest; record the
            # outcome regardless. The first sudo in this single tty prompts (if
            # needed); subsequent sudos reuse the cached credential.
            wrapped.append(
                f'if ( {job["snippet"]} ); then '
                f'echo "{job["name"]}=OK" >> {_priv_results_path}; '
                f'else echo "{job["name"]}=FAIL" >> {_priv_results_path}; fi'
            )
        combined_priv_cmd = '\n'.join(wrapped)

        # A box whose sudo asks nothing needs no terminal, so the settings
        # apply behind the progress bar instead of interrupting it with a note
        # about a password that will never be asked for. `sudo -n -v`, as the
        # deploy script asks it: under the default `verifypw=all` it passes
        # only when every sudoers entry for the user is NOPASSWD.
        sudo_asks = True
        if not verbose:
            try:
                sudo_asks = run_ssh_command_with_output(
                    'sudo -n -v', timeout_secs=30).returncode != 0
            except (subprocess.SubprocessError, OSError):
                sudo_asks = True

        if not sudo_asks:
            if progress:
                progress.set_detail('box settings')
            try:
                run_ssh_command_with_output(combined_priv_cmd, timeout_secs=600)
            except (subprocess.SubprocessError, OSError):
                pass  # each job's own result, read back below, says what failed
        else:
            if not verbose and progress:
                progress.pause()
                click.echo('Applying box settings (the box asks for its sudo password)...')
            elif verbose:
                click.echo()

            # 600s, not the 300s default: this session waits on a human typing
            # the sudo password late in the run, when the operator may have
            # stepped away — the timeout should only guard a genuine hang.
            run_ssh_command_interactive(combined_priv_cmd, timeout_secs=600, allow_sudo_prompt=True)

            if not verbose and progress:
                progress.resume()
            elif verbose:
                click.echo()

        # Read back per-job results over the captured channel, then clean up.
        priv_read = run_ssh_command_with_output(
            f'cat {_priv_results_path} 2>/dev/null; rm -f {_priv_results_path}'
        )
        priv_results = {}
        for line in (priv_read.stdout or '').splitlines():
            if '=' in line:
                k, _, v = line.partition('=')
                priv_results[k.strip()] = v.strip()

        for job in priv_jobs:
            job['render'](priv_results.get(job['name']) == 'OK')

    # Step 7c: host packages (_host_ops.HOST_APT_PACKAGES -- BlueZ, which
    # Ubuntu Server lacks and every BLE/BluFi command needs on the host).
    # After the session above, so a box-config grant it just wrote is live.
    # Nothing to do is the common case and costs nothing: the probe already
    # answered, so there is no round trip and no `apt-get update`. Otherwise
    # it installs over BatchMode with `sudo -n` on the box-config apt-get
    # grant; it never prompts, and a failure prints the one command to run by
    # hand and never fails the update.
    if progress:
        progress.update("Checking host packages...")
    log('Checking host packages...', nl=False)

    host_pkg_status, host_pkg_color, host_pkg_warning = _host_packages_step(
        facts, ssh_host, username, _host_runner)
    log_status(host_pkg_status, host_pkg_color)
    if host_pkg_warning:
        click.secho(host_pkg_warning, fg='yellow', err=True)

    # Step 7d: the PicoTech SDK packages, once Step 7d's repo is in. Before
    # the rebuild gate, because the headers are part of the daemon's source
    # hash: re-reading it here is what makes this run rebuild the daemon
    # with PicoScope support instead of taking the "already up to date" exit.
    if picotech_sdk_wanted:
        if progress:
            progress.update("Installing PicoTech SDK...")
        log('Installing PicoTech SDK...', nl=False)
        sdk_status, sdk_color, sdk_warning = _picotech_sdk_step(
            ssh_host, username, _host_runner, repo_ready=picotech_repo_ready)
        log_status(sdk_status, sdk_color)
        if sdk_warning:
            click.secho(sdk_warning, fg='yellow', err=True)
        # Re-read even after a failure: a partial install can leave a family.
        facts['DAEMON_SDK_HEADERS'] = _read_sdk_headers(run_ssh_command_with_output)
        facts['DAEMON_SOURCE_HASH'] = _read_daemon_hash(run_ssh_command_with_output)
        daemon_build_wanted, daemon_reason = _daemon_needs_build(
            facts, force=force)
        if verbose:
            click.secho(
                f'  Scope daemon: {"will rebuild" if daemon_build_wanted else "skip"}'
                f' ({daemon_reason})', fg='cyan')

    # The Step 2d upgrade, for a box that had no box-config grant until Step 7.
    if not ca_upgraded:
        _run_host_ca_step()

    # No git updates, no box/→root flatten work, and the docker-build inputs
    # match what's already cached: a second consecutive `lager update` would
    # otherwise still stop every Docker container on the box, remove them, and
    # rebuild — redundant after a successful run and a common source of flaky
    # behavior. `hash_mismatch` participates here so the auto-invalidation
    # feature also fires on a deps-only change (Dockerfile/requirements moved
    # but code is in sync); previously this branch ignored the hash and the
    # rebuild silently never happened.
    #
    # Source state alone is not enough to declare success: an update that
    # failed after Step 8 (containers stopped and REMOVED) leaves a box that
    # reads as "in sync" here — git pulled fine, the stored hash predates the
    # failure — but has nothing running at all. Early-exiting then reports
    # success on a dead box, so the verdict also requires the lager container
    # to be running: 'container-down' falls through to the rebuild path below
    # and brings the box back up. `--force` still skips the early-exit
    # unconditionally.
    # Secret files must be owned by uid 33 (the container user), not merely
    # mode 0600. 0600 grants the owner alone, so a secrets file left under a
    # different owner — e.g. copied onto the box by hand — locks the runtime
    # out of it the moment anything tightens the mode. The symptom is silent:
    # secret injection returns empty and scripts fail nowhere near the cause.
    #
    # BEFORE the rebuild gate on purpose, like the host-CLI reconcile below.
    # This is a heal, not part of building an image, and the box that most
    # needs it is the one already running current code: an operator whose
    # secrets stopped working reaches for `lager update`, and if the repair
    # sat after the gate that update would early-exit "already up to date"
    # and fix nothing. Running it here costs one short SSH round-trip on the
    # fast path and makes the remedy work whenever it is reached for.
    #
    # `lager update` is the only path that runs with real privilege, so it is
    # where the repair belongs; the box's boot script can only warn when it
    # lacks the grant. Best-effort throughout — an unreadable secrets file must
    # never be the reason an update fails — so boxes that miss the repair still
    # get the boot warning telling them what to run.
    run_ssh_command_with_output(_secret_ownership_shell_cmd(), timeout_secs=30)

    _gate = _rebuild_gate_verdict(
        facts,
        git_sync_confirmed=git_sync_confirmed,
        needs_pull=needs_pull,
        needs_flatten=needs_flatten,
        hash_mismatch=hash_mismatch,
        force=force,
        daemon_needs_build=daemon_build_wanted,
        usb202_change=usb202_change,
    )
    _box_v = ''   # assigned for real below whenever _gate stays 'skip'
    _tree_v = ''  # ditto; the host-CLI reconcile compares against it
    if _gate == 'skip':
        import re as _re

        # Prefer the box's source-declared `__version__` over the CLI
        # version. Reads `cli/__init__.py` at HEAD via `git show`, which
        # works even when the file isn't in the working tree (cone-mode
        # boxes). HEAD is unchanged in this branch (no pull), so one read
        # suffices.
        _vp = _re.match(r'^v?(\d+\.\d+\.\d+)$', release_version)
        if _vp:
            _box_v = _vp.group(1)
            _tree_v = _box_v
        else:
            _src_v = _read_box_source_version(run_ssh_command_with_output)
            _box_v = _src_v if _src_v else cli_version
            # For the staleness check, only trust an actually-read source
            # version — the cli_version fallback is a display default, and
            # comparing it against the box would manufacture mismatches.
            _tree_v = _src_v

        # Liveness alone can't tell whether the RUNNING container was built
        # from the code now in the tree: an update that pulled and then
        # exited before the container stop (BuildKit preflight failure, an
        # interrupt in the pull->stop window) leaves the old build serving
        # while git reads in sync. The deployed-version record catches that;
        # fall through and rebuild instead of stamping the new version onto
        # a box still running the old one.
        if _deployed_version_stale(_tree_v, facts.get('ETC_VERSION', '')):
            _gate = 'stale-deploy'

    if _gate == 'skip':
        # Host CLI reconcile (~/.lager_venv; see _host_cli). Box code is
        # unchanged this run, but the host-OS CLI may be missing, broken, or
        # older — e.g. a box that was already current when this feature
        # shipped. Fixing it here means boxes pick the CLI up on any routine
        # update, not only on version bumps. Soft-fail: the box itself is
        # healthy, so a host-CLI problem must not fail the run — and the
        # "already at version" message below stays untouched either way
        # (CI greps for it).
        _host_note = ''
        _host_note_color = None
        _host_action = host_cli_reconcile_action(
            facts.get('HOST_CLI_VERSION', '').strip(), _tree_v,
            code_changed=False,
        )
        if _host_action == 'install':
            if host_python_supported(facts):
                if progress:
                    progress.update("Reconciling host CLI...")
                log('Reconciling host CLI...', nl=False)
                # First install downloads the CLI's deps from PyPI; the
                # sparse-checkout add in the command lazily fetches the cli/
                # blobs, with network just proven by the Step 3 fetch.
                _host_res = run_ssh_command_with_output(
                    host_cli_install_cmd(), timeout_secs=300
                )
                if _host_res.returncode == 0:
                    _out = (_host_res.stdout or '').strip()
                    _host_new_v = _out.splitlines()[-1].strip() if _out else ''
                    log_status(f'OK ({_host_new_v or "version unknown"})', 'green')
                    _host_note = f'Host CLI updated to {_host_new_v or "(version unknown)"}'
                else:
                    log_status('FAILED', 'yellow')
                    _host_note = (
                        'Warning: host CLI install failed: '
                        f'{host_cli_failure_message(_host_res.returncode)}'
                    )
                    _host_note_color = 'yellow'
            else:
                _raw_py = facts.get('HOST_PY_VERSION', '').strip()
                _host_note = (
                    f'Host CLI not installed: host python3 '
                    f'{_raw_py or "version unknown"} is older than the '
                    'CLI\'s 3.10 floor.'
                )
                _host_note_color = 'yellow'
        elif _host_action == 'skip-unknown' and verbose:
            click.echo(
                '  Host CLI: box version unreadable; leaving the installed '
                'CLI as is.'
            )

        # Reconcile /etc/lager/version on the box with the local cache.
        # Previously this branch only updated the local ~/.lager file, so if
        # the box's /etc/lager/version was stale (e.g. an earlier update
        # exited via this same path before the file was ever written) the
        # next `lager hello` would surface the stale version and the user
        # would re-run `lager update` thinking the previous one didn't take.
        if not write_box_version_file(_box_v):
            if progress:
                progress.finish(success=False)
            log_error('Error: Failed to reconcile /etc/lager/version on the box')
            click.echo('The local cache shows the box is up to date, but writing the version file on the box failed.', err=True)
            click.echo(f'Manually fix with: ssh {ssh_host} "echo \\"{_box_v}|{cli_version}\\" > /etc/lager/version"', err=True)
            ctx.exit(1)

        # Same for /etc/lager/ref. The reconciliation above was added because
        # this branch left /etc/lager/version stale; /etc/lager/ref arrived
        # later and did not get the same treatment, so the only call to
        # store_deployed_ref sat past this exit and an already-up-to-date run
        # never wrote the file at all.
        #
        # That is the case it is most needed in. _read_box_head_sha says so
        # itself: "an 'already up to date' run against a box whose ref file is
        # missing or stale is exactly when someone is trying to find out what
        # the box is running." Worse than merely absent -- the documented way
        # to check a deploy took is that `lager hello` names a ref, so a
        # missing file here reports failure for a deploy that succeeded.
        if not store_deployed_ref(
            deployed_ref_label, _read_box_head_sha(run_ssh_command_with_output)
        ):
            click.secho(
                'Warning: the CLI did not record the deployed ref in /etc/lager/ref; '
                '`lager hello` will not be able to say which ref this box is on.',
                fg='yellow', err=True,
            )

        if progress:
            progress.finish(success=True)
        if _box_v and box:
            update_box_version(box, _box_v)
        click.echo()
        click.secho(
            f'{box_name} is already at version {_box_v} ({target_version})',
            fg='green', bold=True,
        )
        if _host_note:
            click.secho(_host_note, fg=_host_note_color)
        _scope_warning = _scope_sdk_warning(facts)
        if _scope_warning:
            click.secho(f'  {_scope_warning}', fg='yellow')
        click.echo()
        ctx.exit(0)

    if _gate in ('container-down', 'stale-deploy'):
        if _gate == 'container-down':
            _fall_msg = (
                'Code is in sync but the lager container is not running '
                '(a previous update may have failed mid-rebuild) — rebuilding '
                'and restarting.'
            )
        else:
            _fall_msg = (
                'Code is in sync but the running container was deployed from '
                'a previous version (a prior update may have stopped before '
                'the rebuild) — rebuilding and restarting.'
            )
        if progress:
            progress.pause()
        click.echo(_fall_msg)
        if progress:
            progress.resume()

    # Step 8a: try to obtain a pre-built image from GHCR — BEFORE the lock and
    # BEFORE the containers stop.
    #
    # The placement carries as much of the design as the pull does:
    #   * the box keeps serving through the whole ~1 GB transfer instead of
    #     being down for it;
    #   * a miss still lands ahead of the stop, so the BuildKit preflight
    #     below can keep its promise to fail fast without taking a box
    #     offline;
    #   * nothing is tagged `lager` yet, so any failure here leaves the box
    #     exactly where it started, still serving its previous version.
    #
    # `--force` skips the pull outright. It promises a clean rebuild from
    # source, and quietly satisfying that from a registry would make the one
    # flag people reach for when a box is misbehaving stop meaning what it says.
    image_ref = None if (force or no_pull) else _box_image_ref_for_version(target_version)
    if image_ref and not _box_image_pull_enabled(pull):
        log(f'Pre-built image exists for {target_version}; '
            'LAGER_BOX_IMAGE_PULL turns pulling off (building locally)')
        image_ref = None
    if image_ref and usb202_on:
        log('USB-202 support is on for this box; the pre-built image leaves it '
            'out (building locally)')
        image_ref = None

    pulled = None
    if image_ref:
        _miss = None
        if progress:
            progress.update("Resolving image...")
        log(f'Resolving {image_ref}...', nl=False)
        _digest, _why = _resolve_image_digest(image_ref)
        if not _digest and _why.startswith('registry unreachable'):
            # This machine cannot reach ghcr.io; the box, which is what pulls,
            # often can (a TLS-inspecting office network, a proxy). Ask it.
            log_status(f'miss here ({_why}); asking the box', 'yellow')
            log(f'Resolving {image_ref} on the box...', nl=False)
            _digest, _why = _resolve_image_digest_on_box(
                run_ssh_command_with_output, image_ref)
        if not _digest:
            _miss = _why
            log_status(f'miss ({_why})', 'yellow')
        else:
            log_status('OK', 'green')
            if progress:
                progress.update("Pulling image...")
            log(f'Pulling {_digest[:16]}... (box still serving)', nl=False)
            _acquired = _acquire_box_image(
                run_ssh_command_with_output,
                image_ref=image_ref,
                digest=_digest,
                expect_version=target_version,
            )
            if _acquired.ok:
                pulled = _acquired
                log_status('OK', 'green')
            else:
                _miss = _acquired.reason
                log_status(f'miss ({_acquired.reason})', 'yellow')
        if _miss:
            # The update is fine either way — it builds locally, exactly as it
            # always has. Only surface the miss outside --verbose when it
            # means someone has to go fix something; see
            # _pull_miss_is_actionable.
            if not verbose and _pull_miss_is_actionable(_miss):
                if progress:
                    progress.pause()
                click.secho(
                    f'Note: pre-built image unusable ({_miss}); '
                    'building on the box instead.',
                    fg='yellow', err=True,
                )
                if progress:
                    progress.resume()
            elif verbose:
                click.echo('  Falling back to a local build.')

    # BuildKit preflight — run BEFORE the lock and the container stop below so a
    # box whose Docker can't build the image fails fast WITHOUT being taken
    # offline. box.Dockerfile uses a `# syntax=` directive and `RUN
    # --mount=type=cache` cache mounts that require BuildKit; Docker >= 23 routes
    # `docker build` through the buildx plugin, so a missing buildx is fatal
    # there. Reaching this point means the update is going to rebuild (the no-op
    # fast path already exited above), so a working buildx is required — probe
    # once and fail with an actionable message instead of stopping the container
    # and then dying minutes into a doomed build.
    #
    # Skipped entirely when the pull above succeeded: `docker tag` needs no
    # buildx. A box on Docker >= 23 without the plugin is PRECISELY the box a
    # pre-built image exists to rescue, and blocking it here would turn the
    # feature away from the fleet it helps most. The check still runs, ahead of
    # the stop, on every path that will actually build.
    def _docker_supports_buildkit():
        # The box image is built with `DOCKER_BUILDKIT=1 docker build`, and on
        # modern Docker (>= 23) that path delegates to the buildx plugin. A
        # plain `docker.io` install (e.g. Ubuntu) reports a recent server
        # version but does NOT bundle buildx, so checking the version alone
        # wrongly passes and the build then dies minutes in with "BuildKit is
        # enabled but the buildx component is missing or broken". So require
        # buildx to actually be present on a modern daemon.
        #
        # FAIL OPEN on anything indeterminate — a probe timeout/transport error,
        # a non-zero rc, or empty/unparseable output. In those cases we return
        # `(True, ...)` so the update proceeds to the build exactly as it did
        # before this preflight existed. This preflight is an optimization for
        # the common, clearly-detectable missing-buildx case (fast, and before
        # the container is stopped); it must never turn a transient SSH/daemon
        # hiccup into a failed update on a box that actually builds fine. A
        # genuine missing buildx that slips through is still caught after the
        # build by the post-build detector, with the same actionable hint.
        try:
            probe = run_ssh_command_with_output(
                "docker buildx version >/dev/null 2>&1 && echo BUILDX; "
                "docker version --format '{{.Server.Version}}' 2>/dev/null",
                timeout_secs=20,
            )
        except subprocess.SubprocessError:
            return True, 'unverified (probe failed)'
        out = (probe.stdout or '').strip()
        if 'BUILDX' in out:
            return True, 'buildx'
        # No buildx token. Only BLOCK on positive evidence of a modern daemon;
        # a failed/empty/unparseable probe is treated as "couldn't determine".
        if probe.returncode != 0:
            return True, f'unverified (docker probe rc={probe.returncode})'
        ver_line = next(
            (ln.strip() for ln in out.splitlines() if ln.strip() != 'BUILDX'),
            '',
        )
        if not ver_line:
            return True, 'unverified (no docker version)'
        try:
            major = int(ver_line.split('-')[0].split('.')[0])
        except (ValueError, IndexError):
            return True, f'unverified ({ver_line})'
        # Docker >= 23 enables BuildKit by default and routes `docker build`
        # through buildx, so a missing buildx plugin is fatal there — the one
        # case we block. Older daemons (< 23) honor DOCKER_BUILDKIT=1 without
        # buildx, so let them through.
        if major >= 23:
            return False, ver_line
        return True, ver_line

    if pulled:
        buildkit_ok, docker_ver = True, 'not needed (using pulled image)'
    else:
        buildkit_ok, docker_ver = _docker_supports_buildkit()
    if not buildkit_ok:
        if progress:
            progress.finish(success=False)
        log_error(
            "Error: this box's Docker can't build the box image, which now "
            "requires BuildKit with the buildx plugin (box.Dockerfile uses "
            f"RUN --mount cache mounts). Detected: {docker_ver}. Install the "
            "buildx plugin on the box (Ubuntu/Debian: "
            "`sudo apt-get install -y docker-buildx`, or Docker's "
            "`docker-buildx-plugin`), then re-run `lager update`."
        )
        # A pull needs no buildx, so this box CAN be updated to any release
        # that has a published image -- it just cannot build one. Without this
        # line the only advice is "install a plugin", which is the slower fix
        # and sometimes not one the operator can apply.
        if not pull and not no_pull and not force:
            click.secho(
                'Alternatively, target a published release tag with --pull: '
                'a pre-built image needs no buildx.',
                fg='yellow', err=True,
            )
        ctx.exit(1)

    # Step 8b: build the image BEFORE the lock and BEFORE the containers stop,
    # the same place the pull above happens and the place `lager install`
    # builds. The box keeps serving through the build, which is the slow part
    # (minutes, 10-15 cold); a failed build leaves it exactly as it was; and a
    # CLI that dies mid-build (a laptop that sleeps) leaves the box running its
    # current version instead of with no container at all. The new image takes
    # the `lager` tag; the running container keeps the image it started from,
    # which becomes dangling and is removed once the new container is up.
    if not pulled:
        if progress:
            progress.update("Building container...")
        log('Building container (this may take several minutes)...')

        ssh_cmd = ['ssh']
        if use_explicit_key:
            ssh_cmd.extend(['-i', key_file])
        elif control_plane_key:
            # Name the identities explicitly. Passing none lets an ssh_config
            # IdentityFile narrow the list to keys this box does not hold —
            # the probe reached it only because it named the defaults itself.
            ssh_cmd.extend(working_identity_args())
        if not use_interactive_ssh:
            ssh_cmd.extend(['-o', 'BatchMode=yes'])
        ssh_cmd.extend(_ssh_mux_opts)
        ssh_cmd.extend([ssh_host,
             'cd ~/box/lager && '
             'DOCKER_BUILDKIT=1 docker build '
             f'--build-arg LAGER_USB202={"1" if usb202_on else "0"} '
             '-f docker/box.Dockerfile -t lager .'])

        build_output_lines = []
        # Always read the build stream so non-verbose mode can still surface a
        # live detail on the progress bar (and so failures still get the last
        # 20 lines). Verbose additionally echoes each line to the terminal.
        process = subprocess.Popen(
            ssh_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
        )
        if process.stdout:
            for line in process.stdout:
                build_output_lines.append(line.rstrip())
                if verbose:
                    click.echo(f'    {line}', nl=False)
                elif progress:
                    summary = _docker_build_line_summary(line)
                    if summary:
                        progress.set_detail(summary)
        return_code = process.wait(timeout=600)

        if return_code != 0:
            if progress:
                progress.finish(success=False)
            log_error('Error: Failed to rebuild Docker container')
            # Show last 20 lines of build output for debugging
            if build_output_lines:
                click.echo()
                click.secho("Docker build output (last 20 lines):", fg='yellow', err=True)
                for line in build_output_lines[-20:]:
                    click.echo(f"  {line}", err=True)
                click.echo()
                # Detect common Docker build errors
                full_output = "\n".join(build_output_lines)
                if "buildx component is missing" in full_output or "install the buildx" in full_output.lower():
                    click.secho(
                        "Hint: the box's Docker has no working buildx plugin, which the "
                        "box image requires. Install it on the box (Ubuntu/Debian: "
                        "`sudo apt-get install -y docker-buildx`), then re-run `lager update`.",
                        fg='yellow', err=True,
                    )
                elif "failed to prepare extraction snapshot" in full_output or (
                    "parent snapshot" in full_output and "does not exist" in full_output
                ):
                    click.secho(
                        "Hint: the box's Docker build cache is corrupted (a cached snapshot "
                        "references a parent that no longer exists). Clear it with: "
                        f"ssh {ssh_host} 'docker builder prune -af' and re-run `lager update`. "
                        "The next build runs cold and can take 10-15 minutes.",
                        fg='yellow', err=True,
                    )
                elif "No space left on device" in full_output:
                    click.secho("Hint: Disk space is full on the box. Run: ssh lagerdata@[BOX_NAME] 'docker system prune -af'", fg='yellow', err=True)
                elif "network" in full_output.lower() and ("timeout" in full_output.lower() or "error" in full_output.lower()):
                    click.secho("Hint: Network issue during build. Check box internet connectivity.", fg='yellow', err=True)
                elif "permission denied" in full_output.lower():
                    click.secho("Hint: Permission issue. Check that the Docker daemon runs and that the user has access.", fg='yellow', err=True)

            # Poison the stored build-inputs hash so the next run can't read this
            # box as up to date: the sentinel never equals a recomputed sha256, so
            # hash_mismatch fires on the retry, blocking the "already at version"
            # early-exit and forcing a rebuild. Deleting the
            # file would NOT do this — _build_hash_mismatch requires both values
            # non-empty. Best-effort: if the write fails, the liveness gate still
            # catches the dead-container case.
            try:
                store_build_hash('FAILED')
            except (subprocess.SubprocessError, OSError):
                pass

            # Nothing has been stopped: the build runs before the stop, so the
            # box still serves its previous version and there is nothing to
            # restart or recover.
            click.secho(
                'The update FAILED and was not applied. Nothing was stopped: the '
                'box still runs its previous version.',
                fg='yellow', err=True,
            )
            ctx.exit(1)
        if verbose:
            click.secho('  Build complete', fg='green')

    # Acquire the auto-lock now — the first action below stops the lager
    # docker container, which would clobber a `lager python` test that's
    # mid-run. Held through the rest of `_update_logic` (container
    # rebuild + restart + health probe + J-Link install + version write)
    # and released on the final success message OR via the atexit hook
    # registered inside `auto_lock_acquire_for_command` for any
    # SystemExit / signal path. The imperative variant (not `with`) is
    # used here because re-indenting ~450 lines of branchy update logic
    # would be far riskier than registering an atexit release.
    # The bar stops for the lock: a box that does not answer, or a lock held
    # by someone else, is reported by the lock code itself, and a line printed
    # over a live bar is torn in two by its next redraw.
    if progress:
        progress.pause()
    _release_update_lock = auto_lock_acquire_for_command(
        resolved_box, box_name or resolved_box, 'update',
        # The release follows the container restart below; see
        # RELEASE_RETRY_SECONDS for why one attempt was not enough.
        release_retry_seconds=RELEASE_RETRY_SECONDS,
    )
    if progress:
        progress.resume()

    # Declare the lock outage this command is about to cause. The `lager`
    # container being stopped on the next line is the process serving the
    # :9000 lock API our own lock lives in, and it stays gone until Step 11
    # brings it back and `wait_for_box_ready` confirms /health answers. Every
    # renewal in between fails for a reason that is not a fault, and left
    # alone those "failures" accumulate into a warning that the lock is at
    # risk — printed on every successful update that rebuilds the container.
    #
    # Resumed after wait_for_box_ready() succeeds, which is precisely when
    # :9000 is known to be answering again. Paired imperatively rather than
    # via `with` because the window spans ~350 lines of branchy logic; the
    # error paths inside it all end in ctx.exit(), whose atexit release stops
    # the heartbeat outright, so a suspension that is never resumed cannot
    # outlive the command.
    _release_update_lock.suspend()

    # Port preflight, before Step 8 stops anything: start_box.sh settles the
    # publish mode and exits 5 when another container holds a host port lager
    # would publish. Stopping first and failing at `docker run` afterwards
    # left the box with no lager container. A start_box.sh that predates the
    # flag would run a full start on it, so ask only one that knows it.
    if progress:
        progress.update("Checking host ports...")
    log('Checking host ports...', nl=False)
    gateway_query = run_ssh_command_with_output(GATEWAY_QUERY, timeout_secs=30)
    if gateway_query.returncode == 0:
        warn_gateway_without_config(
            parse_gateway_query(gateway_query.stdout),
            lambda msg, **kw: click.secho(msg, err=True, **kw),
        )
    preflight = run_ssh_command_with_output(
        "cd ~/box && if grep -q -- '--preflight' start_box.sh; then "
        "chmod +x start_box.sh && ./start_box.sh --preflight; fi",
        timeout_secs=60,
    )
    if preflight.returncode == START_BOX_PORT_CONFLICT:
        if progress:
            progress.finish(success=False)
        log_status('FAILED', 'red')
        log_error('Error: a host port lager publishes is held by another container')
        if preflight.stdout:
            click.echo(preflight.stdout, err=True)
        click.echo('Nothing was stopped; the box still runs its current lager container.', err=True)
        ctx.exit(1)
    log_status('OK', 'green')

    # Step 7e: build a stale scope daemon while the box still serves, against
    # the image the box is about to run: the pulled digest, or the `lager`
    # image Step 8b just built. Here, after the port preflight, so the only
    # way out between this and the stop is a failure of the stop itself. Never
    # fatal -- on any failure start_box.sh builds it during the start, as it
    # always did.
    if daemon_build_wanted:
        if progress:
            progress.update("Building scope daemon...")
        log('Building scope daemon (box still serving)...', nl=False)
        try:
            _daemon_res = run_ssh_command_with_output(
                _daemon_prebuild_cmd(
                    _digest_ref(image_ref, pulled.digest) if pulled else 'lager'),
                timeout_secs=900,
            )
            _daemon_rc, _daemon_out = _daemon_res.returncode, _daemon_res.stdout
        except (subprocess.SubprocessError, OSError) as exc:
            _daemon_rc, _daemon_out = _DAEMON_SCRIPT_FAILED, type(exc).__name__
        log_status(*_daemon_prebuild_verdict(_daemon_rc))
        if verbose and _daemon_rc not in (0, _DAEMON_SCRIPT_SKIPPED) and _daemon_out:
            click.echo(_daemon_out, err=True)

    # Step 8: Stop containers
    if progress:
        progress.update("Stopping containers...")
    log('Stopping containers...', nl=False)

    run_ssh_command_with_output(
        'docker stop lager pigpio 2>/dev/null || true && '
        'docker rm lager pigpio 2>/dev/null || true',
        timeout_secs=30
    )
    log_status('OK', 'green')

    # When build inputs changed (`hash_mismatch`) or with --force, wipe the
    # cargo/npm persistence volumes (mounted by start_box.sh) —
    # a Dockerfile change can move the rust/node toolchain, and a stale volume
    # would shadow the new image's tree with the old one. `|| true` keeps both
    # the first-run case (volumes don't exist yet) and the "in use" case
    # non-fatal; the prior `docker rm` already detached this container.
    if must_wipe_image:
        # `force` short-circuits the wipe independently of the build-hash, so
        # report the actual reason rather than always claiming a hash change.
        _wipe_reason = '--force' if force and not hash_mismatch else 'build inputs changed'
        # No image is deleted here. The new image already holds the `lager`
        # tag -- pulled and tagged below, or built in Step 8b -- and the old one
        # is reclaimed by the cleanup once the box is back up. Deleting it here
        # cost ~4 s of downtime on every pulled update, and on the build path
        # it would now delete the image just built.
        if progress:
            progress.update("Resetting build volumes...")
        log(f'Resetting build volumes ({_wipe_reason})...', nl=False)

        # `--force` also drops the daemon's cargo/target volumes and its
        # recorded hash, so start_box.sh recompiles from cold rather than
        # reusing a warm target dir. A hash change alone leaves them: they
        # are keyed by content, and a warm target is the difference between
        # a seconds-long rebuild and a ~2 min one.
        _daemon_reset = (
            f'docker volume rm {" ".join(_DAEMON_VOLUMES)} 2>/dev/null || true; '
            f'rm -f {_DAEMON_HASH_FILE}; '
        ) if force else ''
        run_ssh_command_with_output(
            f'{_daemon_reset}'
            'docker volume rm lager-cargo lager-npm-global 2>/dev/null || true',
            timeout_secs=30
        )
        log_status('OK', 'green')

    # Step 9: obtain the `lager` image — promote the pulled one, or build it.
    if pulled:
        if progress:
            progress.update("Tagging image...")
        log('Tagging pulled image as lager...', nl=False)
        _pulled_ref = _digest_ref(image_ref, pulled.digest)
        _tag_res = run_ssh_command_with_output(
            _docker_tag_cmd(_pulled_ref), timeout_secs=60)
        if _tag_res.returncode == 0:
            log_status('OK', 'green')
            # Drop the digest reference now that `lager` points at the image.
            # Leaving it attached is what would stop the `docker image prune
            # -f` below from EVER reclaiming a superseded image: prune removes
            # only images with no references left, so a lingering digest ref
            # parks every old ~1 GB release on the box permanently.
            run_ssh_command_with_output(
                _docker_untag_cmd(_pulled_ref), timeout_secs=60)
        else:
            # Local retag of an image we just verified should not fail. If it
            # does, `lager` still names the previous image, so restart that
            # rather than build now: a build after the stop is the box down for
            # minutes, which is what building before the stop exists to avoid.
            log_status('FAILED', 'red')
            if progress:
                progress.finish(success=False)
            log_error('Error: could not tag the pulled image as lager')
            recover = run_ssh_command_with_output(
                'cd ~/box && chmod +x start_box.sh && LAGER_SKIP_BUILD=1 ./start_box.sh',
                timeout_secs=600,
            )
            if recover.returncode in (0, 3) and wait_for_box_ready(resolved_box, timeout_s=60):
                click.secho('The update FAILED and was not applied. The box restarted on '
                            'its previous version.', fg='yellow', err=True)
            else:
                click.secho('The update FAILED and the box was left with its services '
                            'stopped. Bring it back up manually with:', fg='red', err=True)
                click.echo(f'  ssh {ssh_host} "cd ~/box && ./start_box.sh"', err=True)
            ctx.exit(1)


    # The build-inputs hash is persisted later (after Step 10 ensures
    # /etc/lager is world-writable) via store_build_hash — writing it here, to a
    # possibly www-data-owned file, failed silently and left a stale hash that
    # forced a rebuild on every subsequent run.

    # Reclaim disk from the image this update replaced, and nothing else; see
    # _image_cleanup_cmd. The build cache is kept unless the box had been
    # building and now runs a pre-built image; see _should_clear_build_cache.
    def _clean_up_images():
        if progress:
            progress.update("Cleaning up images...")
        log('Cleaning up old images...', nl=False)
        try:
            _rm = run_ssh_command_with_output(
                _image_cleanup_cmd(facts.get('IMAGE_ID', '')),
                timeout_secs=120,
            )
            log_status('OK' if _rm.returncode == 0 else 'skipped', 'green')
        except subprocess.TimeoutExpired:
            # The box is serving (or about to be); a slow cleanup must not
            # turn a good update into a traceback that skips writing the version.
            log_status('skipped (timed out)', 'yellow')

        if _should_clear_build_cache(pulled, facts):
            log('Clearing build cache (box now runs a pre-built image)...', nl=False)
            try:
                _prune = run_ssh_command_with_output(
                    'docker builder prune -af >/dev/null 2>&1; true',
                    timeout_secs=900,
                )
                log_status('OK' if _prune.returncode == 0 else 'skipped', 'green')
            except subprocess.TimeoutExpired:
                log_status('skipped (timed out)', 'yellow')
        elif pulled and verbose:
            log('Build cache kept: the image replaced was not built on this box. '
                f'To clear it: ssh {ssh_host} docker builder prune -af')

    # Step 10: Create the on-box directories needed before the container
    # starts — /etc/lager (start_box.sh writes here) and the customer-binaries
    # mount point (the container runs as www-data and writes uploaded binaries
    # there; creating it 777 up front keeps docker from auto-creating it
    # root-owned at mount time). Batched into one call. /etc/lager is fatal on
    # failure; customer-binaries is best-effort (`{ ...; } || true`).
    # Note: subpaths *inside* customer-binaries (e.g. the
    # ``openocd/flash-loaders/`` tree consumed by da1469x_loader.py) are
    # created by start_box.sh on every container start — they don't need
    # pre-creation here because they're not mount targets, only paths
    # inside an existing mount.
    if progress:
        progress.update("Setting up directories...")
    log('Setting up directories...', nl=False)

    # Full paths match the sudoers whitelist in the deployment script; mkdir,
    # chown and chmod are idempotent and passwordless via sudoers.
    #
    # /etc/lager is written by two users and needs to be writable by both:
    #   - the container, which runs as www-data (uid 33)     -> owner
    #   - start_box.sh + this command, which run on the host
    #     as the box's login user                            -> group
    # It used to be `chmod 777`, which granted that by making the directory
    # WORLD-writable — any local account could replace box_config.json,
    # saved_nets.json or the org secrets. Owner www-data + group <box user> +
    # setgid gives both writers what they need and nobody else. `chown` before
    # `chmod` so the setgid bit isn't applied to a group we're about to change.
    #
    # Note the 2-argument forms: the sudoers spec is `chown * /etc/lager`, which
    # matches exactly one argument before the path, so `chown -R ...` would not
    # match it. Only the directory's own group and mode matter here — the
    # renderers and store_build_hash replace files via tmp+rename, which needs
    # permission on the directory, not on the file being replaced.
    dirs_result = run_ssh_command_with_output(
        'sudo /bin/mkdir -p /etc/lager && '
        'sudo /bin/chown 33:"$(id -g)" /etc/lager && '
        'sudo /bin/chmod 2775 /etc/lager && '
        '{ mkdir -p ~/third_party/customer-binaries && '
        'chmod 777 ~/third_party/customer-binaries; } || true',
        timeout_secs=30
    )
    if dirs_result.returncode != 0:
        if progress:
            progress.finish(success=False)
        log_status('FAILED', 'red')
        log_error('Error: Failed to create /etc/lager on the box')
        click.echo('This is usually a sudo permission issue. SSH into the box and run:', err=True)
        click.echo(f'  ssh {ssh_host}', err=True)
        click.echo('  sudo mkdir -p /etc/lager && sudo chown 33:"$(id -g)" /etc/lager '
                   '&& sudo chmod 2775 /etc/lager', err=True)
        click.echo('Then run `lager update` again.', err=True)
        ctx.exit(1)
    log_status('OK', 'green')


    # Persist the build-inputs hash now that /etc/lager is group-writable by this
    # user (Step 10). This is what lets the next run's cache-validity check short-circuit to
    # the no-op fast path instead of rebuilding; a stale hash defeats it. Unlike
    # the old unchecked write, store_build_hash verifies success and we surface a
    # visible warning on failure rather than silently leaving a stale hash.
    if new_build_hash and not store_build_hash(new_build_hash):
        click.secho(
            'Warning: the CLI did not persist the build hash to /etc/lager/build-hash; '
            'the next `lager update` can rebuild even when nothing changed.',
            fg='yellow', err=True,
        )

    # Record which image is actually running. See store_image_source: the
    # build hash alone cannot tell a pulled image from a built one.
    store_image_source(
        # The build hash covers the build-input files only, so a build with
        # and without the USB-202 library would record the same value.
        f'ghcr:{pulled.digest}' if pulled
        else f'local:{new_build_hash}:usb202={"1" if usb202_on else "0"}'
    )

    # Record WHICH ref produced this code. See store_deployed_ref: the version
    # file records a number, and a branch that has not been bumped past the
    # last release serializes to the same string as the release tag, so
    # without this nothing on the box distinguishes the two.
    if not store_deployed_ref(deployed_ref_label, _read_box_head_sha(run_ssh_command_with_output)):
        click.secho(
            'Warning: the CLI did not record the deployed ref in /etc/lager/ref; '
            '`lager hello` will not be able to say which ref this box is on.',
            fg='yellow', err=True,
        )

    # Work out which version to record. The write itself happens after the
    # container is running, further down: a failed write must not leave the box
    # with no lager container, which is exactly what exiting here used to do.
    # A version tag (v0.3.14 / 0.3.14) is used directly. For a branch target
    # we ask the box for the closest preceding `vX.Y.Z` tag at HEAD via
    # `git describe`, which reflects the actual code on disk — not the CLI's
    # own version, which used to make `Storing version... OK (0.18.3)` print
    # after a rollback to a v0.18.2 ref. Falls back to the CLI version only
    # when the box has no tags at all (brand-new repo) or the closest tag
    # isn't semver-shaped (downstream `compare_versions` parses `X.Y.Z` ints).
    import re
    version_pattern = re.match(r'^v?(\d+\.\d+\.\d+)$', release_version)
    if version_pattern:
        box_cli_version = version_pattern.group(1)
    else:
        # Branch target — read `__version__` from `cli/__init__.py` on the
        # box's post-pull HEAD. The file is the source of truth (releases
        # bump it before tagging), so this gives the right answer for both
        # tagged release commits and untagged work-in-progress commits.
        # `git show HEAD:cli/__init__.py` works even on cone-mode boxes
        # where the file isn't in the working tree.
        src_version = _read_box_source_version(run_ssh_command_with_output)
        box_cli_version = src_version if src_version else cli_version

    # Step 11: Start container
    if progress:
        progress.update("Starting container...")
    log('Starting lager container...', nl=False)

    try:
        # LAGER_SKIP_BUILD=1: Step 9 already built the `lager` image (with full
        # build-error reporting), so tell start_box.sh to skip its own
        # redundant `docker build` and go straight to `docker run`. Without
        # this the image was built twice per update. The remaining timeout
        # budget now covers `docker run` + any user pip/cargo/npm installs
        # (box_config), not a from-scratch build.
        # The USB-202 flag, when given, is recorded by start_box.sh in the box's
        # marker, so later updates (and the dashboard) keep the choice.
        _usb202_arg = ''
        if with_usb202 is not None:
            _usb202_arg = ' --with-usb202' if with_usb202 else ' --without-usb202'
        result = run_ssh_command_with_output(
            'cd ~/box && chmod +x start_box.sh && LAGER_SKIP_BUILD=1 ./start_box.sh'
            + _usb202_arg,
            timeout_secs=600
        )

        if result.returncode != 0:
            if progress:
                progress.finish(success=False)
            log_status('FAILED', 'red')
            log_error('Error: Failed to start lager container')
            # Show error output even in non-verbose mode so users can see what went wrong
            if result.stdout:
                click.echo('Container output:', err=True)
                click.echo(result.stdout, err=True)
            if result.stderr:
                click.echo(result.stderr, err=True)
            ctx.exit(1)
        log_status('OK', 'green')
    except subprocess.TimeoutExpired:
        if progress:
            progress.finish(success=False)
        log_error('Error: Container startup timed out after 10 minutes')
        click.echo()
        click.echo('The container takes too long to start. One of these is the cause:', err=True)
        click.echo('  1. The box is slow or overloaded', err=True)
        click.echo('  2. Docker pulls or builds a large image', err=True)
        click.echo('  3. The startup script hangs', err=True)
        click.echo()
        click.echo('Try:', err=True)
        click.echo(f'  ssh {ssh_host} "docker logs lager"', err=True)
        click.echo(f'  ssh {ssh_host} "docker ps -a"', err=True)
        ctx.exit(1)

    # Record the version now that the container runs again. This write used to
    # come before Step 11, so a failure exited with the old container already
    # torn down and nothing started in its place: the box lost its service over
    # a bookkeeping file. `lager install` already records state after the box is
    # up, and this matches it. The box is serving by the time we get here, so a
    # failure below is worth reporting and no longer takes the box down.
    if box_cli_version:
        if progress:
            progress.update("Storing version...")
        log('Storing version...', nl=False)

        if not write_box_version_file(box_cli_version):
            if progress:
                progress.finish(success=False)
            log_status('FAILED', 'red')
            log_error('Error: Failed to write version file to /etc/lager/version')
            click.echo('The box runs the new code, but the CLI did not record the version.', err=True)
            click.echo()
            click.echo('Manually fix with:', err=True)
            click.echo(f'  ssh {ssh_host} "printf \'%s\\n\' \\"{box_cli_version}|{cli_version}\\" > /etc/lager/version"', err=True)
            ctx.exit(1)
        log_status(f'OK ({box_cli_version})', 'green')

    # Wait for the on-box services to become reachable. Previously this was a
    # blind `time.sleep(5)`; on slower boxes the on-box services could still be
    # initializing past that window, so subsequent steps would race against an
    # unready service and the user would re-run `lager update` thinking the
    # previous one didn't take. Poll /health on both :9000 and :5000 with a
    # 60s ceiling.
    if progress:
        progress.update("Waiting for services...")
    log('Waiting for box services...', nl=False)
    if not wait_for_box_ready(resolved_box, timeout_s=60):
        if progress:
            progress.finish(success=False)
        log_status('FAILED', 'red')
        log_error('Error: Box services did not respond within 60s after restart')
        click.echo(f'The lager container runs, but /health on {resolved_box} (ports 9000/5000) did not return 200.', err=True)
        click.echo('Investigate with:', err=True)
        click.echo(f'  ssh {ssh_host} "docker logs lager --tail 50"', err=True)
        click.echo(f'  ssh {ssh_host} "docker ps"', err=True)
        ctx.exit(1)
    log_status('OK', 'green')

    # The lock server is answering again (wait_for_box_ready probes /health on
    # 9000, which is the lock API itself), so renewals can resume and any
    # failure reported from here on is real signal. See the matching
    # .suspend() before Step 8.
    _release_update_lock.resume()

    # Step 12: Verify the lager container is up, and check J-Link presence —
    # one SSH call returns both. The customer-binaries directory was already
    # created back in the "Setting up directories" step.
    if progress:
        progress.update("Verifying...")
    log('Verifying...', nl=False)

    verify_result = run_ssh_command_with_output(
        "docker ps --filter 'name=lager' --format '{{.Names}}\t{{.Status}}'; "
        "echo '---LAGER-JLINK---'; "
        "find ~/third_party -name JLinkGDBServerCLExe 2>/dev/null | head -n 1"
    )
    container_lines = []
    jlink_path = ''
    _past_marker = False
    for line in verify_result.stdout.splitlines():
        if line.strip() == '---LAGER-JLINK---':
            _past_marker = True
            continue
        if _past_marker:
            if line.strip():
                jlink_path = line.strip()
        elif line.strip():
            container_lines.append(line.strip())

    if container_lines:
        log_status('OK', 'green')
    else:
        if progress:
            progress.finish(success=False)
        log_status('FAILED', 'red')
        log_error('Error: lager container is not running after startup')
        click.secho(
            'The container stopped immediately after it started. Check logs on the box:',
            fg='yellow', err=True
        )
        click.echo(f'  ssh {ssh_host} "docker logs lager --tail 50"', err=True)
        click.echo(f'  ssh {ssh_host} "docker ps -a | grep lager"', err=True)
        ctx.exit(1)

    if verbose and container_lines:
        click.echo()
        click.secho('Container status:', fg='blue', bold=True)
        for line in container_lines:
            click.echo(f'  {line}')
        click.echo()

    # Once the box is serving again, on both paths: the old image is the one
    # the stopped container ran, dangling now that `lager` names the new one.
    _clean_up_images()

    # Step 13: Install J-Link when the verify call above didn't find it.
    # Failure here is non-fatal — only SEGGER probes are lost; OpenOCD ships
    # in the container and drives ST-Link, CMSIS-DAP and FTDI.
    if jlink_path:
        log('Checking J-Link...', nl=False)
        log_status('OK (already installed)', 'green')
    else:
        if progress:
            progress.update("Installing J-Link...")
        log('Installing J-Link (downloading from segger.com)...', nl=False)

        # Installation script run on the box.
        install_script = """#!/bin/bash
set -e

USERNAME="${USER}"
THIRD_PARTY_DIR="/home/${USERNAME}/third_party"

# Check if already installed
if find "$THIRD_PARTY_DIR" -name JLinkGDBServerCLExe 2>/dev/null | grep -q .; then
    echo "J-Link already installed"
    exit 0
fi

mkdir -p "$THIRD_PARTY_DIR"
cd /tmp

echo "Downloading J-Link debian package..."
DEB_URL="https://www.segger.com/downloads/jlink/JLink_Linux_x86_64.deb"

if command -v wget &> /dev/null; then
    wget --post-data="accept_license_agreement=accepted" -q --show-progress -O JLink.deb "$DEB_URL" 2>&1 || \\
        wget -q --show-progress -O JLink.deb "$DEB_URL" 2>&1
elif command -v curl &> /dev/null; then
    curl -L -d "accept_license_agreement=accepted" -# -o JLink.deb "$DEB_URL" 2>&1 || \\
        curl -L -# -o JLink.deb "$DEB_URL" 2>&1
else
    echo "Error: Neither wget nor curl available"
    exit 1
fi

if [ ! -f JLink.deb ] || [ ! -s JLink.deb ]; then
    echo "Download failed"
    exit 1
fi

echo "Extracting J-Link..."

# Use dpkg-deb if available (most reliable), otherwise use ar
if command -v dpkg-deb &> /dev/null; then
    dpkg-deb -x JLink.deb extracted
    if [ -d extracted/opt/SEGGER ]; then
        JLINK_DIR=$(find extracted/opt/SEGGER -maxdepth 1 -type d -name "JLink*" | head -n 1)
        if [ -n "$JLINK_DIR" ]; then
            mv "$JLINK_DIR" "$THIRD_PARTY_DIR/"
            echo "J-Link installed to $THIRD_PARTY_DIR/$(basename $JLINK_DIR)"
            rm -rf extracted JLink.deb
            echo "Installation complete"
            exit 0
        fi
    fi
    echo "Error: Could not find J-Link in package"
    rm -rf extracted JLink.deb
    exit 1
elif command -v ar &> /dev/null; then
    ar x JLink.deb

    if [ -f data.tar.xz ]; then
        tar xJf data.tar.xz ./opt/SEGGER 2>&1 | grep -v "Cannot utime|Cannot change mode" || true
    elif [ -f data.tar.gz ]; then
        tar xzf data.tar.gz ./opt/SEGGER 2>&1 | grep -v "Cannot utime|Cannot change mode" || true
    else
        echo "Error: Package format not recognized"
        exit 1
    fi

    if [ -d opt/SEGGER ]; then
        JLINK_DIR=$(find opt/SEGGER -maxdepth 1 -type d -name "JLink*" | head -n 1)
        if [ -n "$JLINK_DIR" ]; then
            mv "$JLINK_DIR" "$THIRD_PARTY_DIR/"
            echo "J-Link installed to $THIRD_PARTY_DIR/$(basename $JLINK_DIR)"
        else
            echo "Error: J-Link directory not found in package"
            exit 1
        fi
    else
        echo "Error: Package extraction failed"
        exit 1
    fi

    cd /tmp
    rm -f JLink.deb control.tar.* data.tar.* debian-binary
    rm -rf opt etc usr var

    echo "Installation complete"
    exit 0
else
    echo "Error: Neither dpkg-deb nor ar available for extracting .deb package"
    echo "Please install dpkg or binutils package"
    exit 1
fi
"""

        # Copy install script to box and execute
        install_result = run_ssh_command_with_output(
            f'cat > /tmp/install_jlink.sh << \'EOF\'\n{install_script}\nEOF\n'
            'chmod +x /tmp/install_jlink.sh && '
            '/tmp/install_jlink.sh && '
            'rm /tmp/install_jlink.sh',
            timeout_secs=180
        )

        if install_result.returncode == 0:
            log_status('OK', 'green')
            if verbose and install_result.stdout:
                for line in install_result.stdout.strip().split('\n'):
                    click.echo(f'    {line}')
        else:
            log_status('FAILED (J-Link probes unavailable)', 'yellow')
            if verbose:
                if install_result.stderr:
                    click.echo(f'    Error: {install_result.stderr.strip()}', err=True)
                click.echo()
                click.echo('    J-Link download failed. You can either:')
                click.echo(f'      1. Copy from another box: deployment/copy_jlink_from_box.sh [SOURCE_BOX] {box_name}')
                click.echo('      2. Manually download from https://www.segger.com/downloads/jlink/')
                click.echo('      3. Use a non-SEGGER probe: OpenOCD ships in the container and')
                click.echo('         drives ST-Link, CMSIS-DAP and FTDI adapters')
                click.echo()

    # Carried to the end-of-run summary: this step is non-fatal, so its
    # warning would otherwise scroll past inside a 19-step progress render
    # that then prints `Complete!` and "updated to version" -- and the box
    # looks fully updated when a shipped feature is silently absent.
    _host_cli_failure = ''

    # Step 14: Host-OS CLI (~/.lager_venv; see _host_cli). Deployed code
    # changed this run, so always reinstall — a version compare can't detect
    # a branch deploy that changed code without bumping `__version__`. Runs
    # after every fatal gate (build, start, health, container verify), so a
    # failed update never advances the host CLI. Non-fatal from here on: the
    # box itself is already updated and healthy.
    if host_python_supported(facts):
        if progress:
            progress.update("Updating host CLI...")
        log('Updating host CLI...', nl=False)
        host_res = run_ssh_command_with_output(
            host_cli_install_cmd(), timeout_secs=300
        )
        if host_res.returncode == 0:
            _out = (host_res.stdout or '').strip()
            host_cli_v = _out.splitlines()[-1].strip() if _out else ''
            if host_cli_v and box_cli_version and host_cli_v != box_cli_version:
                # Claiming success while the versions disagree would hide a
                # real problem (e.g. a stale ~/box/cli left by a failed add).
                log_status(f'OK ({host_cli_v}; box tree is {box_cli_version})', 'yellow')
            else:
                log_status(f'OK ({host_cli_v or "version unknown"})', 'green')
        else:
            log_status('FAILED', 'yellow')
            _host_cli_failure = host_cli_failure_message(host_res.returncode)
            click.secho(
                f'Warning: host CLI install failed: {_host_cli_failure}',
                fg='yellow', err=True,
            )
            # Unconditionally, not behind --verbose: several of these messages
            # now say "see the error above", and for years the one for exit 42
            # guessed at a cause ("is the python3-venv package installed?")
            # that was wrong on every box where the real error was
            # `[Errno 20] Not a directory`. The command's own stderr is the
            # only thing that actually knows.
            if host_res.stderr and host_res.stderr.strip():
                for _line in host_res.stderr.strip().splitlines()[-5:]:
                    click.echo(f'  {_line}', err=True)
            click.echo(
                '  The box works without it. Manual fix: '
                f"ssh {ssh_host} 'python3 -m venv ~/.lager_venv && "
                "~/.lager_venv/bin/pip install ~/box/cli'",
                err=True,
            )
    else:
        _raw_py = facts.get('HOST_PY_VERSION', '').strip()
        click.secho(
            'Warning: skipping host CLI install — host python3 '
            f'{_raw_py or "version unknown"} is older than the CLI\'s '
            '3.10 floor.',
            fg='yellow', err=True,
        )

    # Update local .lager cache with the box version (already written to the
    # box itself back in the "Storing version" step).
    if box_cli_version and box:
        update_box_version(box, box_cli_version)

    # Finish progress bar
    if progress:
        progress.finish(success=True)

    # End-of-run summary.
    _to_version = box_cli_version or target_version
    click.echo()
    click.secho(
        f'{box_name} updated to version {_to_version} ({target_version}) '
        f'in {_format_duration(time.monotonic() - _update_started)}',
        fg='green', bold=True,
    )
    if _host_cli_failure:
        click.secho(
            f'  Host CLI on the box host was NOT updated: {_host_cli_failure}',
            fg='yellow',
        )
    _scope_warning = _scope_sdk_warning(facts)
    if _scope_warning:
        click.secho(f'  {_scope_warning}', fg='yellow')
    click.echo()

    # Release the auto-lock on the success path. SystemExit/error paths
    # above are covered by the atexit hook registered when the lock was
    # acquired. Idempotent — calling twice is harmless.
    _release_update_lock()


# ---------------------------------------------------------------------------
# Click wrapper
#
# `lager update`  (canonical)  — update
#
# Registered as a top-level command in cli/main.py. There used to be a second
# `lager box update` surface delegating to the same logic; it was removed in
# favor of the shorter top-level spelling.
# ---------------------------------------------------------------------------


def _update_options(fn):
    """Shared option decorators for `lager update`. Kept in one place so the
    command signature and the decorator list can't drift apart."""
    for opt in reversed([
        click.option('--box', required=False, help='Lager Box name or IP'),
        click.option('--yes', is_flag=True, help='Skip confirmation prompt'),
        click.option('--version', required=False, help="Version to update to: a release tag (e.g. v0.21.3), a branch (main, staging), or a full 40-character commit SHA (default: this CLI's release tag)"),
        click.option('--verbose', '-v', is_flag=True, help='Show detailed output (default shows progress bar only)'),
        click.option('--check', is_flag=True, help='Dry run: report what will change without modifying the box'),
        click.option('--force', is_flag=True, help='Update even if the box reports it is already up to date, and force a clean rebuild (wipes the cached image and cargo/npm volumes)'),
        click.option('--pull', is_flag=True, help='Pull the pre-built box image from GHCR for a release tag instead of building it on the box (falls back to a local build on any miss)'),
        click.option('--no-pull', is_flag=True, help='Never pull a pre-built image; always build on the box'),
        click.option('--skip-picoscope', is_flag=True, help='Do not install the PicoTech SDK on a box that has none'),
        click.option('--with-usb202', is_flag=True, help='Build the MCC USB-202 library into this box\'s image, and keep it on later updates. The pre-built image leaves it out, so a box with it on always builds on the box'),
        click.option('--without-usb202', is_flag=True, help='Leave the MCC USB-202 library out of this box\'s image from now on (the default)'),
        click.option('--fork', metavar='OWNER/REPO', default=None, help='Deploy --version from a public GitHub fork (e.g. octocat/lager) instead of lagerdata/lager. Requires --version; always builds on the box. The box goes back to lagerdata on the next update without --fork'),
        click.option('--firewall-allow', 'firewall_allow', multiple=True, type=NetworkParamType(), help="Box on a remote Mac only, repeatable: write and load a pf firewall anchor so that only loopback, Docker Desktop's VM network and this network (CIDR) reach the Box's ports, replacing any earlier list. Without it, an update loads that Mac's anchor again if it has one and adds none. An error for a Linux Box"),
    ]):
        fn = opt(fn)
    return fn


@click.command(name='update')
@click.pass_context
@_update_options
def update(ctx, box, yes, version, verbose, check, force, pull, no_pull,
           skip_picoscope, with_usb202, without_usb202, fork, firewall_allow):
    """Update box code from GitHub repository"""
    if pull and no_pull:
        raise click.UsageError('--pull and --no-pull are mutually exclusive')
    if with_usb202 and without_usb202:
        raise click.UsageError('--with-usb202 and --without-usb202 are mutually exclusive')
    if pull and with_usb202:
        raise click.UsageError(
            '--pull and --with-usb202 are mutually exclusive: the pre-built image '
            'leaves the USB-202 library out'
        )
    if pull and fork:
        raise click.UsageError(
            '--pull and --fork are mutually exclusive: pre-built images exist '
            'only for lagerdata/lager release tags'
        )
    _update_logic(
        ctx,
        box=box, yes=yes, version=version, verbose=verbose, check=check, force=force,
        pull=pull, no_pull=no_pull, skip_picoscope=skip_picoscope, fork=fork,
        firewall_allow=firewall_allow,
        with_usb202=True if with_usb202 else (False if without_usb202 else None),
    )
