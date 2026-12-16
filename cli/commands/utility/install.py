# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.commands.utility.install

    Install lager box code onto a new box
"""
import click
from click.exceptions import Abort, Exit
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from importlib import resources
from ...address_utils import validate_ip_or_hostname, VALID_FORMATS_CHEATSHEET
from ...box_storage import (
    RELEASE_RETRY_SECONDS,
    add_box,
    auto_lock_around_command,
    empty_box_name_error,
    get_box_ip,
    get_box_user,
    default_install_timeout_seconds,
    install_lock_ttl_seconds,
)
from ...core.ssh_utils import host_in_known_hosts
from ...core.param_types import NetworkParamType
from ...errors import ssh_error, LagerError
from ..box._host_ops import (
    BOXCFG_SUDOERS_MARKER,
    boxcfg_sudoers_bootstrap_cmd,
    boxcfg_sudoers_content,
    host_package_names,
    host_service_names,
    is_valid_unix_username,
)
from ..box._gateway import (
    START_BOX_PORT_CONFLICT,
    gateway_query_argv,
    parse_gateway_query,
    warn_gateway_without_config,
)
from ..box._ssh import (
    _LAGER_BOX_KEY,
    box_has_control_plane,
    lager_box_key_if_present,
    probe_box_identity,
    ssh_identity_args,
)
from ..box.ssh_setup import provision_lager_box_key
# Reuse update's single answer to "does this version have a published image?"
# rather than re-deriving it. That agreement is load-bearing: the same test
# lives in setup_and_deploy_box.sh, and a third copy here is a third thing to
# drift.
from .update import _box_image_ref_for_version
from .update import ProgressBar, _docker_build_line_summary
from . import _deploy_view
# The same state-file writer and box readers `lager update` uses, so the two
# commands record a deploy identically.
from .update import (
    _format_duration as _format_elapsed,
    _read_box_head_sha,
    _read_box_source_version,
    _read_build_hash,
    _state_file_write_cmd,
    default_box_version,
    default_version_notice,
    fork_ref_label,
    resolve_fork_version_ref,
    resolve_version_ref,
    validate_fork,
)


def no_usable_identity_error(ssh_host, ip):
    """The box accepted no SSH key this machine can offer.

    Reached only when the operator declines to set the key up now — install
    offers to do that itself, so this is the "no thanks" exit rather than a
    dead end.

    Deliberately *not* "password authentication failed". Install used to
    offer a password fallback here, but a hardened box sets
    `PasswordAuthentication no`, so ssh never sent the password it had just
    asked the operator for — and reported a password problem for what is an
    identity problem. That sent people hunting for a wrong password when
    the box had simply never authorized this machine's key.
    """
    return LagerError(
        f'{ssh_host} did not accept any SSH key this machine can offer.',
        cause=(
            'Key authentication failed for every identity ssh tried, including '
            f'{_LAGER_BOX_KEY} when it exists.'
        ),
        fixes=[
            f'Authorize this machine once, then re-run install: lager ssh-setup --box {ip}',
            f'Or copy a key yourself: ssh-copy-id {ssh_host}',
            'If the box also refuses passwords (PasswordAuthentication no), a key has '
            'to be installed on it out of band before either will work.',
        ],
    )


def get_script_path(script_name: str, subdir: str = "scripts") -> Path:
    """Get path to deployment script from package resources.

    This function finds deployment scripts that are packaged with the CLI,
    allowing `lager install` to work from pip-installed versions.

    Args:
        script_name: Name of the script file (e.g., "setup_and_deploy_box.sh")
        subdir: Subdirectory within deployment ("scripts" or "security")

    Returns:
        Path to the script file
    """
    if subdir == "scripts":
        package = "cli.deployment.scripts"
    elif subdir == "security":
        package = "cli.deployment.security"
    else:
        raise ValueError(f"Unknown subdir: {subdir}")

    # Try importlib.resources first (works for pip-installed package)
    try:
        script_files = resources.files(package)
        script_traversable = script_files.joinpath(script_name)

        # For regular directory installs, we can get the path directly
        # by converting the Traversable to a string and checking if it exists
        potential_path = Path(str(script_traversable))
        if potential_path.exists():
            return potential_path

        # For zip/wheel imports, extract to temp directory
        temp_dir = Path(tempfile.gettempdir()) / "lager_deployment" / subdir
        temp_dir.mkdir(parents=True, exist_ok=True)
        dest = temp_dir / script_name

        # Read content and write to temp file
        content = script_traversable.read_bytes()
        dest.write_bytes(content)
        dest.chmod(0o755)  # Make executable
        return dest

    except (ModuleNotFoundError, FileNotFoundError, TypeError, AttributeError):
        pass

    # Fallback: check if scripts are in cli/deployment (dev mode)
    cli_root = Path(__file__).parent.parent.parent
    dev_path = cli_root / "deployment" / subdir / script_name
    if dev_path.exists():
        return dev_path

    raise FileNotFoundError(f"Deployment script not found: {script_name}")


def box_sudo_needs_a_terminal(ssh_host, identity_args, isatty=None) -> bool:
    """True when the deploy will need a sudo password and cannot ask for it.

    False whenever stdin is a terminal (sudo asks there), and when `sudo -n
    true` succeeds on the box (no password needed). An ssh failure counts as
    "no": the connectivity check above already passed, and the deploy script
    reports a real sudo failure itself.
    """
    isatty = isatty or (lambda: sys.stdin.isatty())
    if isatty():
        return False
    try:
        probe = subprocess.run(
            ["ssh", *identity_args, "-o", "BatchMode=yes", ssh_host, "sudo -n true"],
            capture_output=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    # 255 is ssh's own failure, not sudo's answer.
    return probe.returncode not in (0, 255)


def _format_duration(seconds):
    """Render a timeout budget the way an operator would say it.

    Whole minutes read as minutes; anything else keeps the seconds so the
    message never rounds a 1750s budget to "29 minutes" and invites someone
    to go looking for a 30-minute literal that is no longer there.
    """
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds} seconds"


# A release tag's own version number. Deliberately the same strict X.Y.Z shape
# `lager update` uses for its final version write, so a pre-release tag reads
# its number from the tree, exactly as update does.
_RELEASE_NUMBER_RE = re.compile(r'^v?(\d+\.\d+\.\d+)$')

# How the deploy script is given the box-config sudoers file to install.
_BOXCFG_CONTENT_ENV = "LAGER_BOXCFG_SUDOERS_CONTENT"
_BOXCFG_MARKER_ENV = "LAGER_BOXCFG_SUDOERS_MARKER"
# ... and the host packages it installs (BlueZ), with the units they bring.
_HOST_PACKAGES_ENV = "LAGER_HOST_APT_PACKAGES"
_HOST_SERVICES_ENV = "LAGER_HOST_SERVICES"
# A box whose SSH keys a control plane manages: the deploy installs no key of
# its own there, and connects with the identity that reached the box.
_KEYS_MANAGED_ENV = "LAGER_BOX_KEYS_MANAGED"
_SSH_IDENTITY_ENV = "LAGER_SSH_IDENTITY"


def _deploy_env(user, *, keys_managed=False, identity=None):
    """The environment setup_and_deploy_box.sh runs in.

    The deploy script opens one sudo session on the box, and that is the only
    password prompt a fresh install needs -- provided /etc/sudoers.d/lager-box-config
    is written in it too. That file used to be written by a second `ssh -t` at
    the end of the install, which was a second prompt. Its text has one source,
    _host_ops, which a shell script cannot import, so it is rendered here and
    handed over.

    Not handed over for a username that is not a plain unix username: the text
    names the user inside a root-owned sudoers file, and the step further down
    already declines to write it for such a name. The deploy script then writes
    its own file alone, exactly as it does when run by hand.

    Stale values are dropped rather than inherited: a LAGER_BOXCFG_* variable
    left in the operator's shell must never become a sudoers file.

    The host package list (_host_ops.HOST_APT_PACKAGES) goes over the same way,
    for the same reason, and is always set: it names no user.

    ``keys_managed``: a control plane manages the box's SSH keys (see
    box_has_control_plane). The script then appends no lager_box key and
    registers none -- one it appended would be a credential the control plane
    never granted, removed by its next sweep and put back by the next install
    -- and connects with ``identity``, the key that reached the box (None for
    ssh's own defaults). Like the sudoers text, never inherited from the shell.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in (_BOXCFG_CONTENT_ENV, _BOXCFG_MARKER_ENV,
                        _HOST_PACKAGES_ENV, _HOST_SERVICES_ENV,
                        _KEYS_MANAGED_ENV, _SSH_IDENTITY_ENV)}
    if keys_managed:
        env[_KEYS_MANAGED_ENV] = "1"
        env[_SSH_IDENTITY_ENV] = identity or ""
    env[_HOST_PACKAGES_ENV] = " ".join(host_package_names())
    env[_HOST_SERVICES_ENV] = " ".join(host_service_names())
    if is_valid_unix_username(user):
        env[_BOXCFG_CONTENT_ENV] = boxcfg_sudoers_content(user)
        env[_BOXCFG_MARKER_ENV] = BOXCFG_SUDOERS_MARKER
    return env


def _install_state_runner(ssh_host, identity_args):
    """Non-interactive ssh runner for the post-deploy state writes.

    BatchMode and no `-t`: nothing here can prompt, so nothing here can sit
    waiting on an operator who stepped away during a long deploy -- which is
    how the old sudo-over-`ssh -t` writes came to fail unseen.
    """
    def run(cmd, timeout_secs=30):
        return subprocess.run(
            ["ssh", *identity_args, "-o", "BatchMode=yes", ssh_host, cmd],
            capture_output=True, text=True, timeout=timeout_secs,
        )
    return run


def _installed_box_version(runner, deployed_ref):
    """The version number the installed tree declares, or ''.

    The same rule as `lager update`'s final version write: a release tag's own
    number, else `__version__` from the installed tree's cli/__init__.py. Never
    the version of the CLI that ran the install -- a box that records the
    CLI's number instead of its own reports a release it is not running.
    """
    m = _RELEASE_NUMBER_RE.match(deployed_ref)
    if m:
        return m.group(1)
    return _read_box_source_version(runner)


def _last_line(text):
    """Last non-blank line of ``text``, stripped, or ''.

    ssh can put banner or known-hosts noise ahead of the line that matters.
    """
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    return lines[-1] if lines else ''


def _state_file_fixes(ssh_host, name, content):
    return [
        f'Log in to the box: ssh {ssh_host}',
        f"Then write the file by hand: printf '%s\\n' {shlex.quote(content)} "
        f"| sudo tee /etc/lager/{name}",
        f'Confirm the result: lager hello --box {ssh_host.split("@", 1)[-1]}',
    ]


def _record_install_state(runner, ssh_host, *, version, cli_version, fork=None):
    """Record what was installed in /etc/lager, and prove the version landed.

    Writes /etc/lager/version, /etc/lager/ref and /etc/lager/build-hash with
    `lager update`'s own writer and readers, checks every exit code, and reads
    the version file back. Raises LagerError naming the file on any failure.

    The version file is what `lager hello` and `lager boxes` report. install
    used to write it through sudo over `ssh -t`, ignore the result, and print
    success regardless, so a failed write left an older release's number on a
    box that had just been installed from a newer one.

    Returns ``(box_version, ref_content, build_hash)``; ``build_hash`` is ''
    when the box reported none, in which case that file is not written.
    """
    if fork:
        # A fork's `vX.Y.Z` is not the release: take the version from the tree,
        # and record the ref as <owner>/<repo>:<ref> (see fork_ref_label).
        deployed_ref, _reset, _fetch = resolve_fork_version_ref(version)
        box_version = _read_box_source_version(runner)
        deployed_ref = fork_ref_label(fork, deployed_ref)
    else:
        deployed_ref, _reset, _fetch = resolve_version_ref(version)
        box_version = _installed_box_version(runner, deployed_ref)
    if not box_version:
        raise LagerError(
            'The CLI did not find the version of the code it installed.',
            cause=(
                f'{deployed_ref} is not a release tag, and cli/__init__.py in '
                'the box checkout declares no __version__.'
            ),
            fixes=[
                f"Inspect the checkout on the box: ssh {ssh_host} 'git -C ~/box log -1'",
                'Then run the install again.',
            ],
        )

    version_content = f'{box_version}|{cli_version}'
    result = runner(_state_file_write_cmd('version', version_content))
    if result.returncode != 0:
        raise LagerError(
            'The CLI did not write /etc/lager/version on the box.',
            cause=_last_line(result.stderr) or f'ssh exited with status {result.returncode}.',
            fixes=_state_file_fixes(ssh_host, 'version', version_content),
        )
    readback = runner('cat /etc/lager/version')
    found = _last_line(readback.stdout) if readback.returncode == 0 else ''
    if found != version_content:
        raise LagerError(
            'The version file on the box does not hold the version the CLI wrote.',
            cause=f'The CLI wrote {version_content!r} and read back {found!r}.',
            fixes=_state_file_fixes(ssh_host, 'version', version_content),
        )

    head_sha = _read_box_head_sha(runner)
    ref_content = f'{deployed_ref}@{head_sha}' if head_sha else deployed_ref
    build_hash = _read_build_hash(runner)
    writes = [('ref', ref_content)]
    if build_hash:
        writes.append(('build-hash', build_hash))
    for name, content in writes:
        result = runner(_state_file_write_cmd(name, content))
        if result.returncode != 0:
            raise LagerError(
                f'The CLI did not write /etc/lager/{name} on the box.',
                cause=_last_line(result.stderr) or f'ssh exited with status {result.returncode}.',
                fixes=_state_file_fixes(ssh_host, name, content),
            )
    return box_version, ref_content, build_hash


def _report_quiet_failure(view, log_path, lines=25):
    """What a failed install shows when the progress bar hid the deploy:
    the errors the script reported, its last lines, and where the rest is."""
    click.echo(err=True)
    if view is not None and view.errors:
        for message in view.errors:
            click.secho(f"Error: {message}", fg='red', err=True)
        click.echo(err=True)
    if view is not None and view.tail:
        click.secho("Last lines of the deploy:", fg='yellow', err=True)
        for line in view.tail[-lines:]:
            click.echo(f"  {line}", err=True)
        click.echo(err=True)
    if log_path is not None:
        click.secho(f"Full log: {_deploy_view.display_path(log_path)}", fg='yellow', err=True)


def _refuse_usb202_on_a_mac(with_usb202, without_usb202):
    """The USB-202 flags pick how a Linux Box's image is built. A Box on a Mac
    always runs the published image, so they mean nothing there: refused
    rather than ignored."""
    if with_usb202 or without_usb202:
        raise click.UsageError(
            '--with-usb202 and --without-usb202 apply only to a Linux Box; a Box '
            'on a Mac runs the published image, which leaves the USB-202 library out.')


@click.command()
@click.pass_context
@click.option("--box", default=None, help="Box name (uses stored IP and username)")
@click.option("--ip", default=None, help="Target box IP address or DNS hostname")
@click.option("--user", default=None, help="SSH username (default: lagerdata, or stored username if using --box)")
@click.option("--version", "version", default=None, help="Version to deploy: a release tag (e.g. v0.21.3), a branch (main, staging), or a full 40-character commit SHA (default: this CLI's release tag). On a Mac, a branch or commit runs on the published image of the release it is based on")
@click.option("--skip-jlink", is_flag=True, help="Skip J-Link installation")
@click.option("--skip-picoscope", is_flag=True, help="Skip PicoScope 7 SDK installation")
@click.option("--skip-firewall", is_flag=True, help="Skip UFW firewall configuration")
@click.option("--firewall-allow", "firewall_allow", multiple=True, type=NetworkParamType(), help="Box on a remote Mac only, repeatable: load a pf firewall anchor so that only loopback, Docker Desktop's VM network and this network (CIDR) reach the Box's ports. Without it, those ports are open to the Mac's network. An error for a Linux Box (use --corporate-vpn)")
@click.option("--skip-verify", is_flag=True, help="Skip post-deployment verification")
@click.option("--corporate-vpn", default=None, help="Corporate VPN interface name (e.g., tun0)")
@click.option("--yes", is_flag=True, help="Skip confirmation prompts")
@click.option("--pull", is_flag=True, help="Use the pre-built box image for a release tag instead of building it on the box (the default; falls back to a local build on any miss)")
@click.option("--no-pull", "no_pull", is_flag=True, help="Never use a pre-built image; always build on the box")
@click.option("--with-usb202", "with_usb202", is_flag=True, help="Build the MCC USB-202 library into the box image, and keep it on later installs and updates. The pre-built image leaves it out, so a box with it on always builds on the box. Linux Box only")
@click.option("--without-usb202", "without_usb202", is_flag=True, help="Leave the MCC USB-202 library out of the box image from now on (the default). Linux Box only")
@click.option("--timeout", type=click.IntRange(min=0), default=None, help="Max seconds for the deploy step, which includes the container build (0=no timeout). Defaults to LAGER_INSTALL_TIMEOUT, or 1800. Raise it on slow hardware -- an emulated guest or a throttled VM can exceed the default on a healthy build.")
@click.option("--fork", metavar="OWNER/REPO", default=None, help="Deploy --version from a public GitHub fork (e.g. octocat/lager) instead of lagerdata/lager. Requires --version; always builds on the box. The box checkout keeps lagerdata/lager as origin, so a later `lager update` without --fork goes back to it")
@click.option("--verbose", "-v", is_flag=True, help="Show every line the deploy prints instead of a progress bar. Without it, the full output goes to a log file under ~/.lager_cache/logs")
def install(ctx, box, ip, user, version, skip_jlink, skip_picoscope, skip_firewall, firewall_allow, skip_verify, corporate_vpn, yes, pull, no_pull, timeout, fork,
            with_usb202, without_usb202, verbose):
    """
    Install lager box code onto a new box
    """
    # Install sets the box's version: no "update the box" warning on the way.
    from ...core.version_skew import suppress_for_this_command
    suppress_for_this_command()
    if pull and no_pull:
        raise click.UsageError('--pull and --no-pull are mutually exclusive')
    if with_usb202 and without_usb202:
        raise click.UsageError('--with-usb202 and --without-usb202 are mutually exclusive')
    if pull and with_usb202:
        raise click.UsageError(
            '--pull and --with-usb202 are mutually exclusive: the pre-built image '
            'leaves the USB-202 library out, so a box with it on builds on the box')
    if skip_firewall and firewall_allow:
        raise click.UsageError('--skip-firewall and --firewall-allow are mutually exclusive')

    # No --version: the release tag matching this CLI (see default_box_version).
    version_defaulted = not version

    # --fork: same rules as `lager update --fork`, checked before anything
    # touches the box. See update.validate_fork / resolve_fork_version_ref.
    if fork:
        _owner, _repo = validate_fork(fork)
        fork = f'{_owner}/{_repo}'
        if version_defaulted:
            raise click.UsageError(
                '--fork needs --version: name the branch, tag or commit to deploy '
                f'from {fork}, e.g. --fork {fork} --version my-branch.'
            )
        resolve_fork_version_ref(version)  # rejects an unfetchable name now, not mid-deploy
        if pull:
            raise click.UsageError(
                '--pull and --fork are mutually exclusive: pre-built images exist '
                'only for lagerdata/lager release tags'
            )
        # A fork never gets the pre-built image (it is built from lagerdata tags).
        no_pull = True

    version = version or default_box_version()

    # Flag wins over the env var, which wins over the default. `--timeout 0`
    # is a real value (no timeout), so test for None rather than falsiness.
    deploy_timeout = timeout if timeout is not None else default_install_timeout_seconds()

    # 1. Resolve box name to IP and username if --box is provided
    if box is not None and not box.strip():
        raise empty_box_name_error()
    if box and ip:
        click.secho("Error: Cannot specify both --box and --ip", fg='red', err=True)
        ctx.exit(1)

    if box:
        # Look up IP from box storage
        stored_ip = get_box_ip(box)
        if not stored_ip:
            from ...box_storage import box_not_found_error
            box_not_found_error(box).die()
        ip = stored_ip

        # Look up username from box storage (if not explicitly provided)
        if user is None:
            stored_user = get_box_user(box)
            user = stored_user or "lagerdata"
    elif ip is None:
        # Neither --box nor --ip: install onto this machine. A remote install,
        # everything below, is untouched by this branch.
        from ._local_install import install_locally, local_ssh_target
        # On Linux this machine is a Box like any other, reached over SSH
        # at its own loopback address: the steps below run unchanged.
        local_target = local_ssh_target(user)
        if local_target is None:
            _refuse_usb202_on_a_mac(with_usb202, without_usb202)
            install_locally(ctx, version=version, version_defaulted=version_defaulted,
                            yes=yes, fork=fork, skip_jlink=skip_jlink,
                            skip_picoscope=skip_picoscope)
            return
        ip, user = local_target
        click.echo(f"No --box or --ip: installing onto this machine, "
                   f"over SSH as {user}@{ip}.")
    else:
        # Default username if not provided
        if user is None:
            user = "lagerdata"

    # 2. Validate address (IP or hostname)
    try:
        ip = validate_ip_or_hostname(ip)
    except ValueError as e:
        click.secho(f"Error: {e}", fg='red', err=True)
        for line in VALID_FORMATS_CHEATSHEET:
            click.echo(line, err=True)
        ctx.exit(1)

    # A loopback address on a Mac that holds a local install record is the
    # Box installed on that Mac. Any other loopback address on a Mac is a port
    # forward, which SSH cannot reach: refused. False on every other
    # platform, where the SSH path below is unchanged.
    from ._local_install import (
        forwarded_loopback,
        forwarded_loopback_error,
        is_local_target,
    )
    if forwarded_loopback(ip):
        raise forwarded_loopback_error(ip, "install")
    if is_local_target(ip):
        _refuse_usb202_on_a_mac(with_usb202, without_usb202)
        from ._local_install import install_locally
        install_locally(ctx, version=version, version_defaulted=version_defaulted,
                        yes=yes, fork=fork, skip_jlink=skip_jlink,
                        skip_picoscope=skip_picoscope)
        return

    ssh_host = f"{user}@{ip}"

    # 3. Verify deploy script exists (check before SSH to avoid wasted effort)
    try:
        deploy_script = get_script_path("setup_and_deploy_box.sh")
        if not deploy_script.exists():
            raise FileNotFoundError(f"Script not found at {deploy_script}")
    except FileNotFoundError as e:
        click.secho("Error: Deployment script not found", fg='red', err=True)
        click.secho(f"Details: {e}", fg='yellow', err=True)
        click.secho("Try reinstalling lager-cli: pip install --upgrade lager-cli", fg='yellow', err=True)
        ctx.exit(1)

    # 4. Check SSH connectivity, and settle which identity the rest of this
    #    command offers the box.
    #
    #    ~/.ssh/lager_box is not one of ssh's default identity filenames, so
    #    without an explicit -i it is never tried — and on a box where it is
    #    the only authorized key, every bare `ssh` below fails. probe_box_identity
    #    offers it first and falls back to ssh's defaults when the box rejects
    #    it, so a box authorized by the operator's own key, or a fresh box that
    #    has never had `lager ssh-setup` run, is unaffected.
    click.echo(f"Checking SSH connectivity to {ssh_host}...")
    identity = None
    try:
        identity, result = probe_box_identity(ssh_host)
        if result.returncode != 0:
            stderr = result.stderr.lower() if result.stderr else ""

            # Check for specific SSH error types
            if "permission denied" in stderr or "publickey" in stderr:
                # No identity this machine holds is authorized. Set the key up
                # here rather than dead-ending on "run lager ssh-setup first":
                # that is one command doing what this one could, and the box
                # password it asks for is the same password install would have
                # needed anyway. `lager ssh-setup` still exists and is still
                # the fix when any OTHER command hits this — it just is not a
                # prerequisite for install.
                click.secho("No SSH key on this machine is authorized on the box.", fg='yellow')
                click.echo()
                if not (yes or click.confirm(
                    "Set up the lager_box key now? (one box-password prompt, "
                    "then the rest of the install runs unattended)",
                    default=True,
                )):
                    no_usable_identity_error(ssh_host, ip).die()
                click.echo()
                # .die() rather than letting the LagerError propagate: this
                # sits inside the broad `except Exception` below, which would
                # otherwise re-wrap it as a generic "SSH connectivity check
                # failed" and discard the guidance it carries. SystemExit is a
                # BaseException and passes straight through — the convention
                # LagerError.die() exists for.
                try:
                    provision_lager_box_key(ssh_host)
                except LagerError as exc:
                    exc.die()
                identity = lager_box_key_if_present()
                click.secho("SSH connection OK", fg='green')
            elif "connection refused" in stderr or "no route to host" in stderr:
                ssh_error(result.stderr, ip, user=user).die()
            elif "host key verification failed" in stderr:
                # Distinguish between new host (not in known_hosts) vs changed key
                if host_in_known_hosts(ip):
                    # Changed key - security concern, require manual intervention.
                    ssh_error("host key verification failed", ip, user=user).die()
                else:
                    # New host - offer to accept the key
                    click.secho("New SSH host detected", fg='yellow')
                    click.echo()
                    click.echo(f"This is the first time connecting to {ip}.")
                    click.echo("The host key needs to be added to your known_hosts file.")
                    click.echo()

                    if yes or click.confirm("Do you want to accept the host key and continue?"):
                        click.echo()
                        click.echo("Accepting host key...")
                        # Use StrictHostKeyChecking=accept-new to accept new keys only.
                        # Re-probe rather than reuse the first answer: the first
                        # attempt never got far enough to learn which identity the
                        # box accepts.
                        identity, accept_result = probe_box_identity(
                            ssh_host,
                            extra_args=("-o", "StrictHostKeyChecking=accept-new"),
                        )
                        if accept_result.returncode == 0:
                            click.secho("Host key accepted!", fg='green')
                        else:
                            accept_stderr = accept_result.stderr.lower() if accept_result.stderr else ""
                            if "permission denied" in accept_stderr or "publickey" in accept_stderr:
                                click.secho("Host key accepted!", fg='green')
                                click.echo()
                                no_usable_identity_error(ssh_host, ip).die()
                            else:
                                click.secho(f"Error: SSH connection failed after accepting host key", fg='red', err=True)
                                if accept_result.stderr:
                                    click.echo(f"Details: {accept_result.stderr.strip()}", err=True)
                                ctx.exit(1)
                    else:
                        click.secho("Installation cancelled.", fg='yellow')
                        ctx.exit(0)
            elif "could not resolve hostname" in stderr or "name or service not known" in stderr:
                ssh_error(result.stderr, ip, user=user).die()
            else:
                LagerError(
                    f'SSH connection to {ssh_host} failed.',
                    cause=(result.stderr or "").strip() or 'ssh exited without explaining why.',
                    fixes=[
                        f'Confirm the box is online: ping {ip}',
                        f'Authorize this machine if it has not been: lager ssh-setup --box {ip}',
                        f'Reproduce it directly: ssh {ssh_host}',
                    ],
                    raw=result.stderr,
                ).die()
        else:
            click.secho("SSH connection OK", fg='green')
    except subprocess.TimeoutExpired:
        LagerError(
            f'SSH connection to {ssh_host} timed out after 15 seconds.',
            cause='The box did not answer. It is offline, or the network drops the packets.',
            fixes=[
                f'Confirm the box is online: ping {ip}',
                'Check your network / VPN connection, then retry.',
            ],
        ).die()
    except FileNotFoundError:
        LagerError(
            "The 'ssh' command was not found on this machine.",
            cause='An SSH client is required to install onto a box.',
            fixes=[
                'macOS/Linux: ssh is usually preinstalled — check with: which ssh',
                'Windows: install OpenSSH, or run this from Git Bash.',
            ],
        ).die()
    except (Exit, Abort):
        raise
    except Exception as e:
        LagerError(
            'SSH connectivity check failed.',
            cause=str(e),
            fixes=[f'Verify the box is online and reachable: lager hello --box {ip}'],
            raw=e,
        ).die()

    click.echo()

    # A Mac is installed by its own steps, run on it. Any answer but "Darwin"
    # to `uname -s`, or no answer, leaves everything below unchanged.
    from ._remote_macos import remote_is_macos
    if remote_is_macos(ssh_host, ssh_identity_args(identity)):
        _refuse_usb202_on_a_mac(with_usb202, without_usb202)
        from ._remote_macos import install_remote_macos
        install_remote_macos(ctx, ssh_host=ssh_host, ip=ip, user=user, box=box,
                             identity_args=ssh_identity_args(identity),
                             version=version, yes=yes, fork=fork,
                             skip_jlink=skip_jlink, skip_picoscope=skip_picoscope,
                             version_defaulted=version_defaulted,
                             firewall_allow=firewall_allow)
        return

    # A Linux Box's firewall is the UFW setup below; it has no CIDR allow
    # list. Refused before the deploy starts, not ignored.
    if firewall_allow:
        raise click.UsageError(
            '--firewall-allow applies only to a Box on a remote Mac. On a Linux '
            'Box, `lager install` sets up a UFW firewall; to let a VPN reach it, '
            'pass --corporate-vpn <interface>.')

    # The deploy's step 2 needs the box's sudo password, and sudo reads it
    # from a terminal. Without one (a pipe, CI, an agent's shell) the install
    # used to fail there, minutes in. Ask now instead.
    if box_sudo_needs_a_terminal(ssh_host, ssh_identity_args(identity)):
        LagerError(
            f"`lager install` needs {user}'s sudo password on {ip}, and there is "
            "no terminal to ask in.",
            cause="The box has no passwordless sudo for this user, and this "
                  "command's input is a pipe or a script.",
            fixes=["Run the same `lager install` command in a terminal window."],
        ).die()

    # A gateway left with no configuration refuses every connection whatever
    # this install does, so say so before the operator waits on a deploy and
    # then blames it.
    try:
        gateway_probe = subprocess.run(
            gateway_query_argv(ssh_host, ssh_identity_args(identity)),
            capture_output=True, text=True, timeout=25,
        )
        gateway_names = (parse_gateway_query(gateway_probe.stdout)
                         if gateway_probe.returncode == 0 else [])
    except (OSError, subprocess.SubprocessError):
        gateway_names = []
    warn_gateway_without_config(gateway_names, click.secho)

    # 5. Display summary and confirm
    click.echo()
    if box:
        click.secho(f"Installing lager to {box} ({ip})...", fg='cyan', bold=True)
    else:
        click.secho(f"Installing lager to {ip}...", fg='cyan', bold=True)
    click.echo(f"  Version: {version}")
    if fork:
        click.echo(f"  Fork: {fork} (not lagerdata/lager)")
    if version_defaulted:
        from ... import __version__ as _cli_version
        from ...update_check import newer_release
        notice = default_version_notice(version, newer=newer_release(_cli_version))
        click.secho("\n".join(f"  {line}" for line in notice.splitlines()), fg='cyan')
    click.echo(f"  User: {user}")
    if verbose:
        # The same on every install, so only in the full account.
        click.echo(f"  Mode: Git sparse checkout (enables 'lager update')")
        click.echo("  Host CLI: ~/.lager_venv (installed from the box checkout)")
    # The image step dominates the wait, so say up front where it will come
    # from. Only release tags have a published image; a branch always builds.
    if fork:
        click.echo("  Box image: build on the box (--fork)")
    elif no_pull:
        click.echo("  Box image: build on the box (--no-pull)")
    elif _box_image_ref_for_version(version):
        click.echo(f"  Box image: pre-built {version} if published, else build on the box")
    else:
        click.echo(f"  Box image: build on the box ('{version}' is not a release tag)")
    if skip_jlink:
        click.echo(f"  Skip J-Link: Yes")
    if skip_picoscope:
        click.echo(f"  Skip PicoScope: Yes")
    if skip_firewall:
        click.echo(f"  Skip Firewall: Yes")
    if corporate_vpn:
        click.echo(f"  Corporate VPN: {corporate_vpn}")
    click.echo()

    if not yes:
        if not click.confirm("Proceed with installation?", default=True):
            click.echo("Installation cancelled.")
            ctx.exit(0)

    click.echo()

    # 6. Run setup_and_deploy_box.sh with --sparse
    #
    # The deploy script restarts the on-box docker container, which would
    # clobber a `lager python` test mid-run if one were active. Acquire
    # the auto-lock for the duration so a concurrent test fail-fasts
    # (dev) or queues (CI) instead of getting killed.
    deploy_started = time.monotonic()
    # Without --verbose, on a terminal: the progress bar `lager update` shows,
    # and the deploy script's output in a log file. Output piped to a file or
    # a CI log keeps every line, as `docker build` does, since nobody watches
    # a bar there. The view reads through a select() loop, which Windows pipes
    # do not support, so there it streams too.
    quiet = not verbose and sys.stdout.isatty() and os.name != 'nt'
    progress = None
    deploy_log_path = None
    deploy_view = None
    if quiet:
        # The deploy's steps, then recording the version and the box-config
        # sudo check below.
        progress = ProgressBar(total_steps=_deploy_view.DEPLOY_STEPS + 2,
                               done_text='Install Complete!')
        deploy_log_path = _deploy_view.new_log_path(box if box is not None else ip)
    else:
        click.secho("Running box deployment...", fg='cyan')
        click.echo("This can take several minutes.\n")

    deploy_args = [str(deploy_script), ip, "--user", user, "--version", version, "--skip-add-box"]
    # Asked once, here, as `lager update` asks it: on a managed box the deploy
    # installs no SSH key of its own.
    deploy_env = _deploy_env(
        user, keys_managed=box_has_control_plane(ssh_host), identity=identity)

    if skip_jlink:
        deploy_args.append("--skip-jlink")
    if skip_picoscope:
        deploy_args.append("--skip-picoscope")
    if skip_firewall:
        deploy_args.append("--skip-firewall")
    if skip_verify:
        deploy_args.append("--skip-verify")
    # Only ever pass the flag that OVERRIDES a default, so the script keeps
    # ownership of what the default is.
    if no_pull:
        deploy_args.append("--no-pull")
    elif pull:
        deploy_args.append("--pull")
    # Neither flag: the script keeps the box's own choice (its marker).
    if with_usb202:
        deploy_args.append("--with-usb202")
    elif without_usb202:
        deploy_args.append("--without-usb202")
    if corporate_vpn:
        deploy_args.extend(["--corporate-vpn", corporate_vpn])
    if fork:
        deploy_args.extend(["--fork", fork])

    # ttl_seconds: the deploy script below tears down the container serving
    # the :9000 lock API and spends most of its run rebuilding it, so this
    # lock survives on its TTL rather than on renewals — it must outlast the
    # script's own timeout. Derived from that timeout rather than fixed, so
    # raising --timeout cannot leave the install's own lock reaped mid-deploy.
    # See install_lock_ttl_seconds.
    #
    # release_retry_seconds: the release is the first request to reach the
    # rebuilt container, and a single attempt lost the race with it coming
    # up, which left the box locked against the next command for the whole
    # TTL above. See RELEASE_RETRY_SECONDS.
    with auto_lock_around_command(
        ip, box or ip, 'install', ttl_seconds=install_lock_ttl_seconds(deploy_timeout),
        release_retry_seconds=RELEASE_RETRY_SECONDS,
        # A box with nothing installed, or one being repaired, has no lock
        # server; that is what install is for, not a warning.
        quiet_unreachable=True,
    ) as lock_session:
        try:
            # Run the deploy script, streaming output to the terminal.
            #
            # Suspended: step 8 of that script removes the lager container
            # and rebuilds the image, which on a cold cache is fifteen-plus
            # minutes with nothing listening on :9000. Renewals across that
            # window cannot succeed, and counting them as failures is how a
            # perfectly healthy install came to print a warning that its
            # lock was about to expire.
            with lock_session.suspended():
                if quiet:
                    with open(deploy_log_path, 'w', encoding='utf-8') as deploy_log:
                        deploy_view = _deploy_view.DeployView(
                            progress, deploy_log, build_summary=_docker_build_line_summary)
                        deploy_rc = _deploy_view.run_quietly(
                            deploy_args, env=deploy_env,
                            timeout=deploy_timeout or None, view=deploy_view)
                else:
                    deploy_rc = subprocess.run(
                        deploy_args,
                        check=False,
                        env=deploy_env,
                        # None = no timeout, which is what --timeout 0 asks for.
                        timeout=deploy_timeout or None,
                    ).returncode

            if deploy_rc != 0 and quiet:
                progress.finish(success=False)
                _report_quiet_failure(deploy_view, deploy_log_path)

            if deploy_rc == START_BOX_PORT_CONFLICT:
                click.echo()
                click.secho("Deployment stopped: a host port lager publishes is held by another container.",
                            fg='red', err=True)
                click.secho("The port and the container are named above. Nothing was stopped, and the",
                            fg='yellow', err=True)
                click.secho("box was not changed beyond its code checkout.", fg='yellow', err=True)
                ctx.exit(1)
            if deploy_rc != 0:
                click.echo()
                click.secho("Deployment failed!", fg='red', err=True)
                click.secho("Check the output above for details.", fg='yellow', err=True)
                ctx.exit(1)

        except subprocess.TimeoutExpired:
            # Say what the budget actually was, not a literal that no longer
            # has to be 30 minutes, and name the way out. The timeout fires
            # during the build, after the old container is already gone, so
            # the operator needs to know a re-run is both safe and cheaper.
            if quiet:
                progress.finish(success=False)
                _report_quiet_failure(deploy_view, deploy_log_path)
            click.echo()
            click.secho(
                f"Deployment timed out after {_format_duration(deploy_timeout)}.",
                fg='red', err=True,
            )
            click.secho(
                "The build can still be healthy -- this budget is not "
                "a verdict on the box.",
                fg='yellow', err=True,
            )
            click.secho(
                f"  Raise it with:  lager install --timeout {deploy_timeout * 2} ...\n"
                f"  or:             LAGER_INSTALL_TIMEOUT={deploy_timeout * 2} lager install ...\n"
                "  (--timeout 0 disables the budget entirely.)",
                fg='yellow', err=True,
            )
            click.secho(
                "Re-running is safe, and reuses whatever layers the interrupted "
                "build already cached.",
                fg='yellow', err=True,
            )
            ctx.exit(1)
        except (Exit, Abort):
            raise
        except Exception as e:
            if quiet:
                progress.finish(success=False)
                if deploy_view is not None:
                    _report_quiet_failure(deploy_view, deploy_log_path)
            click.echo()
            click.secho("Deployment failed!", fg='red', err=True)
            ctx.exit(1)

    if not quiet:
        click.echo()
        click.secho(
            f"Box deployment complete in {_format_elapsed(time.monotonic() - deploy_started)}!",
            fg='green', bold=True)
        click.echo()

    def say(message='', **style):
        """A line of the --verbose account; the progress bar stands in for it."""
        if not quiet:
            click.secho(message, **style)

    # 6.5. Record what was installed, in /etc/lager.
    #
    # `lager hello` and `lager boxes` report the first field of
    # /etc/lager/version, so this write is what an operator sees. It goes
    # through the writer `lager update` uses, over non-interactive ssh, and a
    # failure ends the install. Printing success over a write that did not
    # happen is how a freshly installed box came to report an older release.
    # The deployment has already made /etc/lager group-writable by this login
    # user, which is all the writer needs -- no sudo. See _record_install_state.
    #
    # The ref is recorded as well (#266): the version file holds only a
    # number, and a branch that has not been bumped declares the same number
    # as the release tag it came from.
    from ... import __version__ as cli_version
    from ...box_storage import update_box_version

    if quiet:
        progress.update('Recording version...')
    say("Recording the installed version on the box...")
    identity_args = ssh_identity_args(identity)
    try:
        box_cli_version, ref_content, build_hash = _record_install_state(
            _install_state_runner(ssh_host, identity_args),
            ssh_host,
            version=version,
            cli_version=cli_version,
            fork=fork,
        )
    except LagerError as exc:
        if quiet:
            progress.finish(success=False)
        exc.die()
    except (subprocess.SubprocessError, OSError) as exc:
        if quiet:
            progress.finish(success=False)
        LagerError(
            'The SSH connection failed while the CLI recorded the installed version.',
            cause=str(exc) or type(exc).__name__,
            fixes=[
                f'Confirm that the box answers: ssh {ssh_host} true',
                'Then run the install again.',
            ],
            raw=exc,
        ).die()
    say(f"Recorded version {box_cli_version} ({ref_content}) on the box", fg='green')
    if not build_hash:
        if quiet:
            progress.pause()
        click.secho(
            "Warning: the box reported no build hash, so the CLI did not write "
            "/etc/lager/build-hash. The next `lager update` has no build inputs to compare.",
            fg='yellow', err=True,
        )
        if quiet:
            progress.resume()

    say()

    # 6.7. Bootstrap passwordless sudo for `lager box-config apply`.
    #
    # `lager box-config apply` needs root on the host for apt-get install,
    # sysctl writes, and mount-path mkdir/chown. Those run over SSH in a
    # non-interactive context (no TTY for sudo to prompt against), so the
    # rule must grant NOPASSWD up front. The rule content lives in
    # _host_ops.boxcfg_sudoers_rules — it must name the actual login user
    # (it previously hardcoded `lagerdata`, so on boxes with a different
    # login user the grant never matched and the verify below always
    # warned "sudo -n apt-get still fails").
    #
    # Idempotent: re-running install overwrites the file with the same
    # content. Failure here is a warning, not fatal — the box is otherwise    # installed; the operator can apply the rule manually later.
    if quiet:
        progress.update('Checking box-config sudo...')
    say()
    say("Configuring passwordless sudo for `lager box-config apply`...", fg='cyan')
    say()

    if not is_valid_unix_username(user):
        # The username lands inside a root-owned sudoers file; refuse to
        # interpolate anything that isn't a plain unix username.
        if quiet:
            progress.pause()
        click.secho(
            f"Warning: username {user!r} is not a plain unix username; skipping the "
            "passwordless-sudo bootstrap. `lager box-config apply` will require "
            "manual sudoers setup on this box. See `lager box-config apply --help` "
            "for the snippet to paste.",
            fg='yellow', err=True,
        )
    else:
        # Skip the bootstrap (and its sudo password prompt) when the grant is
        # already live — marker file present AND `sudo -n apt-get` actually
        # works as this user, the same functional probe `lager update` uses.
        # Re-installs then never prompt here at all. This matters because the
        # prompt lands at the very end of a long install, when the operator
        # may have stepped away.
        try:
            precheck = subprocess.run(
                ["ssh", *identity_args, "-o", "BatchMode=yes", ssh_host,
                 f"test -f {BOXCFG_SUDOERS_MARKER} "
                 "&& sudo -n DEBIAN_FRONTEND=noninteractive apt-get --version >/dev/null 2>&1"],
                capture_output=True, timeout=15,
            )
            already_configured = precheck.returncode == 0
        except Exception:
            already_configured = False

        if already_configured:
            # The usual case now, on a fresh box as well as a re-install: the
            # deploy script wrote this file in its own sudo session (see
            # _deploy_env), so there is nothing left here to ask a password for.
            say("Passwordless sudo for `lager box-config` already configured", fg='green')
        else:
            # Everything from here may print or prompt: no bar over it.
            if quiet:
                progress.pause()
            # Said only on this branch. It used to be printed before the check,
            # so an install that went on to ask for nothing still told the
            # operator to expect a prompt.
            click.echo("(One-time setup. The box asks for the sudo password.)")
            sudoers_cmd = boxcfg_sudoers_bootstrap_cmd(user)

            try:
                # Interactive: waits on a human typing the box's sudo password
                # at the end of a long install. A 120s timeout here killed the
                # bootstrap mid-prompt for a slow (or absent) operator, so give
                # them 10 minutes; the timeout only guards a genuine hang.
                bootstrap_result = subprocess.run(
                    ["ssh", "-t", *identity_args, ssh_host, sudoers_cmd],
                    timeout=600,
                )
                if bootstrap_result.returncode != 0:
                    click.secho(
                        "Warning: The sudoers rule did not install. `lager box-config apply` "
                        "will require manual sudoers setup on this box. See `lager box-config "
                        "apply --help` for the snippet to paste.",
                        fg='yellow', err=True,
                    )
                else:
                    # Verify: marker file written by the bootstrap above (means the
                    # current rule shape was installed) + functional apt-get probe
                    # (means the NOPASSWD/SETENV grant is live). Marker name carries
                    # a version suffix so older boxes upgrading to a future rule
                    # shape re-bootstrap automatically.
                    verify_result = subprocess.run(
                        ["ssh", *identity_args, "-o", "BatchMode=yes", ssh_host,
                         f"test -f {BOXCFG_SUDOERS_MARKER} "
                         "&& sudo -n DEBIAN_FRONTEND=noninteractive apt-get --version >/dev/null 2>&1"],
                        capture_output=True, timeout=15,
                    )
                    if verify_result.returncode == 0:
                        say("Passwordless sudo for `lager box-config` configured", fg='green')
                    else:
                        click.secho(
                            "Warning: Sudoers file installed but `sudo -n apt-get` still fails. "
                            "Check /etc/sudoers.d/lager-box-config on the box for syntax issues.",
                            fg='yellow', err=True,
                        )
            except (subprocess.TimeoutExpired, Exception) as e:
                click.secho(
                    f"Warning: Sudoers bootstrap failed: {e}. `lager box-config apply` "
                    "will require manual sudoers setup.",
                    fg='yellow', err=True,
                )

    if quiet:
        progress.finish(success=True)
    click.echo()
    # The install's own time, taken before any question below waits on a person.
    install_elapsed = time.monotonic() - deploy_started

    # The name the next steps use: the box's, once it has one.
    step_box = box if box is not None else '[BOX_NAME]'

    # 7. Prompt to add box to .lager config (skip if --box was used since it's already configured)
    if not box and not yes:
        if click.confirm("Add this box to your configuration?", default=True):
            box_name = click.prompt("Box name", type=str)
            if box_name and box_name.strip():
                add_box(box_name.strip(), ip, user=user, version=box_cli_version)
                click.secho(f"Added '{box_name}' -> {ip} to .lager config", fg='green')
                step_box = box_name.strip()
            else:
                click.secho("Skipped adding box to config (empty name)", fg='yellow')
    elif box:
        # Update existing box with correct version
        update_box_version(box, box_cli_version)

    # One closing line, in the shape `lager update` ends with.
    click.secho(
        f"{box if box is not None else ip} installed with version {box_cli_version} ({ref_content}) "
        f"in {_format_elapsed(install_elapsed)}",
        fg='green', bold=True)
    # The log, when the bar hid something worth reading again.
    if quiet and deploy_view is not None and deploy_view.warnings:
        click.echo(f"Full log: {_deploy_view.display_path(deploy_log_path)}")

    # Next steps only where they say something the operator could not guess:
    # a box not saved under a name before this install, or a branch or fork,
    # whose later updates need --version. A reinstall of a saved box on a
    # release has none -- install has just checked the CLI reaches the box,
    # and every command warns when the box and CLI versions differ.
    is_release = resolve_version_ref(version)[2].startswith('refs/tags/')
    if box is not None and is_release and not fork:
        return
    click.echo()
    click.secho("Next steps:", fg='cyan')
    click.echo(f"  - Verify that the box works: lager hello --box {step_box}")
    # The box is already on `version`, so a bare update right now does nothing.
    if fork:
        click.echo(f"  - To pull later commits from the fork: lager update --box {step_box} --fork {fork} --version {version}")
        click.echo(f"  - To go back to a release: lager update --box {step_box} --version <vX.Y.Z>")
    elif is_release:
        click.echo(f"  - After you upgrade the CLI, update the box to match: lager update --box {step_box}")
    else:
        click.echo(f"  - To pull later commits on {version}: lager update --box {step_box} --version {version}")