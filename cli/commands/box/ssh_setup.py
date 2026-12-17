# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
`lager ssh-setup` -- install this machine's lager_box SSH key on a box.

Wraps the ssh-keygen / ssh-copy-id dance (see
cli/deployment/scripts/setup_ssh_key.sh for the shell ancestor) so a
user who hits "Permission denied (publickey,password)" can fix it with
one command instead of knowing the key path and ssh-copy-id incantation.

Formerly `lager authorize`; renamed because "authorize" read like
authentication once `lager login` (gateway auth) arrived. A hidden
`authorize` alias warns and forwards.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from typing import Optional

import click

from ._ssh import (
    _KEY_FALLBACK_DESTS,
    _LAGER_BOX_KEY,
    BOX_KEYS_DIR,
    box_accepts_a_password,
    box_has_control_plane,
    ensure_lager_box_keypair,
    key_installed_on_box,
    key_registered_on_box,
    register_lager_box_key,
    registered_key_name,
    remove_lager_box_key,
    resolve_box_user,
)
from ...box_storage import resolve_and_validate_box
from ...core.net_group import BoxCommand
from ...errors import LagerError

logger = logging.getLogger(__name__)

# The reason the managed-box note gives instead of the box's stderr. On such a
# box both registration steps fail by design: the key directory is root-owned
# and the sudo grant excludes it. The raw stderr adds nothing the operator can
# act on, runs over two lines, and names the key file, whose name carries this
# machine's user and host name into any log the note is pasted into.
MANAGED_KEY_DIR_REASON = "the key directory is managed by the control plane"


def one_line_reason(detail: str) -> str:
    """`detail` from :func:`register_lager_box_key`, fit for a one-line note.

    The stderr of a failed remote write spans a line per failed step, which
    broke the sentence it was interpolated into; this joins it with "; ".
    The registered key's filename is replaced with a placeholder, because it
    is built from this machine's user and host name and the warning is the
    kind of output that gets pasted into tickets and chat.
    """
    key_name = registered_key_name()
    parts = [ln.strip() for ln in (detail or "").splitlines() if ln.strip()]
    text = "; ".join(parts) or "unknown error"
    return text.replace(key_name, "lager-box-<this-machine>.pub")


def registration_sudoers_line(box_user: str) -> str:
    """The grant a restricted-sudo fleet needs for registration to work.

    Lager does NOT install this. Three cases and only one of them needs it:
    an unmanaged box's key directory is writable by the box user already; a
    fleet whose box user has broad NOPASSWD is covered by the `sudo -n`
    fallback; and a fleet that scopes sudo tightly should add this through
    its own provisioning, because that is the system that decided the
    directory should be root-owned and is the right place to decide who may
    write to it.

    Scoped to the filename shape rather than the directory: a sudoers
    wildcard does not match "/", so it cannot reach outside. It does not
    confine the box user, whose choice of key content this is — on a box
    where that user is already root-equivalent that changes nothing, and on
    one where it is not, this is a grant worth reading before adding.
    """
    return (
        f"{box_user} ALL=(ALL) NOPASSWD: "
        f"/usr/bin/tee {BOX_KEYS_DIR}/lager-box-*.pub"
    )


def control_plane_error(dest: str, *, removed: bool) -> LagerError:
    """Why this command will not authorize itself on a managed box.

    Reached only when nothing on this machine can reach the box at all. A key
    installed here would be a credential the control plane never granted,
    cannot see in its own records, and cannot revoke when the operator leaves
    — one more standing key on every box, and no more access than the grant
    the operator is missing.

    So the fix is a grant, not a key. The control plane installs the
    operator's own key on every box they are granted and takes it off again
    when they are not; asking them to file a second key of their own would
    hand them the credential to look after instead.
    """
    cause = (
        "A control plane manages this box's SSH keys, and nothing on this "
        "machine reaches it — so there is no access here to set up."
    )
    if removed:
        cause += (
            " A key was installed to ask the question and has been removed "
            "again, leaving the box as it was found."
        )
    return LagerError(
        f"Not authorizing this machine on {dest} directly.",
        cause=cause,
        fixes=[
            "Ask an admin to grant you access to this box in the control "
            "plane. Your own key is installed on every box you are granted, "
            "and removed again when you are not.",
            "Then re-run this command; it will find the box already reachable.",
        ],
    )


def register_or_warn(dest: str, *, key_path: str = _LAGER_BOX_KEY,
                     quiet_when_managed: bool = False) -> bool:
    """Register the key in the box's key directory, warning if it fails.

    Not fatal. By the time this runs the key is installed and authenticating,
    so the command has done its headline job; what registration adds is
    durability. It is worth a visible warning rather than silence, because
    the failure mode it prevents is invisible until the day someone rebuilds
    the box's authorized_keys and every operator loses access at once.

    `lager update` calls this rather than keeping its own copy. It had one,
    and the copy went on telling operators of control-plane-managed boxes to
    widen sudo for months after this one stopped — advice that reopens
    precisely what the tight scoping closed. Both callers name the same key
    today; the argument is what keeps that true by construction rather than
    by coincidence.
    """
    ok, detail = register_lager_box_key(dest, key_path=key_path)
    if ok:
        return True
    # The raw text stays available to whoever turns on debug logging; the
    # notes below print a sanitized form (unmanaged) or a fixed reason
    # (managed).
    logger.debug("key registration on %s failed: %s", dest, detail)

    # A write that failed is not evidence the key is missing. On a box a
    # control plane has hardened, the key directory is root-owned and this
    # write can never succeed — so on the ordinary box, where the key is
    # already registered, the failure means nothing and the warning below was
    # simply false. It said so on every ssh-setup and every update.
    #
    # Only True suppresses it: False is a real "not registered", and None is
    # "could not ask", where the warning is still the better guess.
    if key_registered_on_box(dest, key_path=key_path) is True:
        return True

    # A control plane owns this box's key directory. Telling the operator to
    # widen sudo here would be advising them to reopen the exact hole that
    # system closed: a box account able to file its own key can mint access no
    # control plane approved, that no revocation reaches, and that outlives the
    # operator. The key they installed is already loose and already at risk of
    # being swept; the honest instruction is to get it managed properly.
    if box_has_control_plane(dest, key_path=key_path):
        # `lager update` passes quiet_when_managed outside --verbose: the note
        # asks nothing of the operator, and printed mid-update it broke the
        # progress bar on every run against a managed box.
        if quiet_when_managed:
            return False
        # No instruction, because there is nothing for the operator to do. The
        # access that lasts on this box is the grant the control plane holds,
        # and it installs their key for them. Telling them to publish a second
        # key of their own would hand them a credential to look after in
        # exchange for access they already have.
        click.secho(
            f"Note: this key is outside the control plane that manages {dest}'s "
            f"SSH keys, so it did not register in {BOX_KEYS_DIR} "
            f"({MANAGED_KEY_DIR_REASON}).\n"
            "  It keeps working until that control plane next locks the box "
            "down, which removes it. Your granted access does not depend on "
            "it — the control plane installs your key on every box you are "
            "granted, and removes it again when you are not.",
            fg="yellow", err=True,
        )
        return False

    box_user = dest.rsplit("@", 1)[0] or "<box-user>"
    click.secho(
        f"Warning: the key works, but it did not register in {BOX_KEYS_DIR} "
        f"on the box ({one_line_reason(detail)}). It will keep working until "
        "something rebuilds the box's authorized_keys, and will not survive that.\n"
        "  Both the direct write and the sudo fallback failed, so this box's "
        "key directory is managed by another system with sudo scoped tightly "
        "enough to exclude Lager. Do NOT widen the directory to fix it — a "
        "writable key directory lets any user on the box authorize any key, "
        "which is what that system closed. Add this grant through the same "
        "provisioning that manages the box, if you want registration here:\n"
        f"    {registration_sudoers_line(box_user)}",
        fg="yellow", err=True,
    )
    return False


def provision_lager_box_key(dest: str) -> bool:
    """Generate, install, verify and register the lager_box key on `dest`.

    The body of `lager ssh-setup`, extracted so `lager install` can call it
    instead of dead-ending on "run this other command first". Returns True
    when the key was already present (nothing to do), False when it was
    installed. Raises :class:`LagerError` for the failures worth stopping
    on; a registration failure is not one of them and only warns.
    """
    if ensure_lager_box_keypair():
        click.echo(f"Generated SSH key at {_LAGER_BOX_KEY}")

    # Ask the box whether the key is actually in its authorized_keys, rather
    # than inferring it from a successful login. A login proves only that
    # SOME identity worked — and an operator with a `Host *` IdentityFile in
    # ssh_config has one for every host — so the old auth probe reported
    # "already authorized" for boxes this key had been purged from, and this
    # command declined to reinstall it. That is the exact repair this command
    # exists to perform, and it could not fire.
    #
    # None means the box could not be asked at all; fall through to
    # ssh-copy-id, which is the right move for a box we cannot reach
    # unattended anyway.
    installed = key_installed_on_box(dest)
    if installed is True:
        _KEY_FALLBACK_DESTS.discard(dest)
        # Still register: this is the path that repairs a box whose key was
        # installed before registration existed, and it costs one keyed
        # round-trip and no prompt.
        register_or_warn(dest)
        return True

    # False means the box answered — an identity authenticated to ask the
    # question — so passwordless SSH to this box already works. On a managed
    # box that is the finished state, not a gap: the control plane installs
    # the operator's own key on every box they are granted. A lager_box key
    # beside it would add a credential to account for and no access at all.
    #
    # Asked here rather than after ssh-copy-id, which is where this check used
    # to live: by then the key was already on the box and the check could only
    # pick which warning to print about it.
    if installed is False and box_has_control_plane(dest):
        click.echo(
            "A control plane manages this box's SSH keys, and one of yours "
            "already reaches it — no separate Lager key is needed."
        )
        _KEY_FALLBACK_DESTS.discard(dest)
        return True

    if shutil.which("ssh-copy-id") is None:
        raise LagerError(
            "ssh-copy-id was not found on this machine.",
            fixes=[
                "Install OpenSSH client tools, or append the key manually:",
                f"  cat {_LAGER_BOX_KEY}.pub | ssh {dest} "
                "'mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys'",
            ],
        )

    # Asked before the promise is made, not after it fails. A hardened box
    # sets PasswordAuthentication no, so ssh-copy-id cannot work there at all
    # — and its failure then blamed the operator for a wrong password that was
    # never accepted, on what is now the commonest kind of box in a managed
    # fleet. False is a real answer; None ("could not ask") falls through and
    # lets the attempt report for itself, because a box that is merely down
    # needs a different thing said about it.
    #
    # That refusal is only for a box none of our keys reaches (`installed` is
    # None). False means an identity just authenticated to answer the probe,
    # and ssh-copy-id logs in with the same agent and default identities, so
    # it installs the key over that login with no password at all.
    reached_by_a_key = installed is False
    takes_a_password = box_accepts_a_password(dest)
    if takes_a_password is False and not reached_by_a_key:
        raise LagerError(
            f"No way to install a key on {dest} from here.",
            cause=(
                "The box accepts only key authentication, so there is no "
                "password to install one with, and none of your keys reaches "
                "it yet."
            ),
            fixes=[
                "If a control plane manages this box, ask an admin to grant "
                "you access there — your key is installed on every box you "
                "are granted.",
                "Otherwise have someone who can already log in add your "
                f"public key: {_LAGER_BOX_KEY}.pub",
            ],
        )

    if reached_by_a_key:
        click.echo(f"Installing key on {dest} over the SSH key that already reaches it.")
    else:
        click.echo(f"Installing key on {dest} — enter the box password when prompted.")
    # -f, because ssh-copy-id's own "is it already installed?" filter has the
    # same blind spot this command was just fixed for: it decides by logging
    # in with the key, and that login succeeds on ANY identity ssh offers —
    # including an ssh_config `Host *` IdentityFile. On such a machine it
    # reports "All keys were skipped because they already exist on the remote
    # system" and installs nothing, for a box the key is demonstrably not on.
    #
    # Skipping the filter is safe precisely because we no longer rely on it:
    # key_installed_on_box above already established the key is absent by
    # grepping authorized_keys, which is exact. Reaching this line means it
    # needs installing.
    #
    # No capture/stdin kwargs: ssh-copy-id must inherit the TTY so its
    # one-time password prompt reaches the user.
    rc = subprocess.run(["ssh-copy-id", "-f", "-i", f"{_LAGER_BOX_KEY}.pub", dest]).returncode
    if rc != 0:
        raise LagerError(
            f"ssh-copy-id to {dest} failed.",
            cause=(
                "The box refused the key that answered a moment ago, or "
                "dropped the connection."
                if reached_by_a_key
                else "Wrong password, or the box rejected the connection."
                if takes_a_password is not False
                else "The box accepts only key authentication — no password "
                     "would have worked."
            ),
            fixes=[
                f"Retry manually: ssh-copy-id -i {_LAGER_BOX_KEY}.pub {dest}",
                "Confirm the box user and password with your admin.",
            ],
        )

    # Verify by presence, not by authentication: a login here would succeed
    # on the operator's own identity whether or not ssh-copy-id landed the
    # key, which is how a silent no-op used to report success.
    if key_installed_on_box(dest) is False:
        raise LagerError(
            "ssh-copy-id reported success but the key is not in the box's "
            "authorized_keys.",
            fixes=[
                f"Check for a full disk or a read-only home on {dest}.",
                f"Append it manually: cat {_LAGER_BOX_KEY}.pub | ssh {dest} "
                "'mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys'",
            ],
        )

    # `installed` was None above: nothing could reach the box, so the question
    # had to wait for a connection that works. Now there is one. A managed box
    # gets the key taken straight back out — it was installed to ask, not to
    # keep, and the alternative is leaving behind exactly the unaccountable
    # credential this refuses to create.
    if box_has_control_plane(dest):
        removed = remove_lager_box_key(dest)
        if not removed:
            click.secho(
                "Warning: the removal failed — the key is still in "
                f"{dest}'s authorized_keys, outside the control plane's "
                "management. Remove it by hand, or let the control plane's "
                "next lockdown sweep it.\n"
                f"    the key to look for: {_LAGER_BOX_KEY}.pub",
                fg="yellow", err=True,
            )
        raise control_plane_error(dest, removed=removed)

    _KEY_FALLBACK_DESTS.discard(dest)
    register_or_warn(dest)
    return False


@click.command(
    name="ssh-setup",
    cls=BoxCommand,
    help="Set up passwordless SSH to a box (enter the box password "
         "once; lager commands work passwordless after).",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def ssh_setup(ctx: click.Context, box: Optional[str]) -> None:
    ip = resolve_and_validate_box(ctx, box)
    dest = f"{resolve_box_user(ip)}@{ip}"

    if provision_lager_box_key(dest):
        click.secho(f"{dest} is already authorized — no password needed.", fg="green")
        return

    click.secho(f"Success — {dest} is authorized.", fg="green")
    click.echo("lager commands for this box now work without a password.")


@click.command(name="authorize", cls=BoxCommand, hidden=True,
               help="Deprecated alias for `lager ssh-setup`.")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def authorize(ctx: click.Context, box: Optional[str]) -> None:
    click.secho(
        "DEPRECATED: `lager authorize` is now `lager ssh-setup`. "
        "The old spelling still works but will be removed in a future release.",
        fg="yellow", err=True,
    )
    ctx.invoke(ssh_setup, box=box)
