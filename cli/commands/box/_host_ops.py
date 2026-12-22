# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Host-side SSH helpers for `lager box-config apply`:
  - apt_install: `sudo apt-get install -y` over SSH
  - sysctl_apply: write /etc/sysctl.d/99-lager-box-config.conf + sysctl --system
  - ensure_host_packages: the HOST_APT_PACKAGES `lager install` and
    `lager update` keep on every box host (BlueZ)

Both use the same passwordless-sudo + BatchMode SSH pattern as
`_mount_prep.ensure_host_path_owned`. When sudo isn't configured, callers
get back a structured failure with a copy-pasteable bootstrap fix.

Pure logic; the SSH transport is injected so unit tests can drive every
branch without a real box.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Dict, List, Optional

from ._ssh import SshRunner, default_ssh_runner, sudo_error_message

SYSCTL_CONF_PATH = "/etc/sysctl.d/99-lager-box-config.conf"
_SYSCTL_HEADER = (
    "# Managed by `lager box-config sysctl`; manual edits are overwritten on apply.\n"
)

# User udev rules live in their own file so they never collide with the
# shipped 99-instrument.rules. The filename matches the `99-*.rules` glob the
# box's `/etc/sudoers.d/lagerdata-udev` NOPASSWD entries already allow, so no
# new sudo grant is needed (provisioned by setup_and_deploy_box.sh).
UDEV_RULES_FILENAME = "99-lager-user.rules"
UDEV_RULES_DIR = "/etc/udev/rules.d/"
UDEV_RULES_PATH = UDEV_RULES_DIR + UDEV_RULES_FILENAME
_UDEV_TMP_PATH = "/tmp/" + UDEV_RULES_FILENAME
_UDEV_HEADER = (
    "# Managed by `lager box-config udev`; manual edits are overwritten on apply.\n"
)

# --- Sudoers ownership contract ---------------------------------------------
#
# Lager knows exactly three files under /etc/sudoers.d/ (it writes the first
# two) and never reads, edits, or removes any other file in that directory:
#
#   lagerdata-udev    cli/deployment/scripts/setup_and_deploy_box.sh
#                     (`lager install` only)
#   lager-box-config  boxcfg_sudoers_bootstrap_cmd() below
#                     (`lager install` and `lager update`)
#   lager-bench-json  no longer written. An operator could paste it from the
#                     error text of the removed `lager dut` command, so older
#                     boxes may still carry it; `lager uninstall` still
#                     removes it by name
#
# Every write is a `tee` to one of those fixed paths, guarded by `visudo -c`.
# There are no globs, no directory recreation, no renames; the only removal is
# `lager uninstall`'s `rm -f` naming those same three paths. Operator- and
# platform-owned files in /etc/sudoers.d/ are safe, by construction.
#
# What is NOT safe is a grant added *inside* one of the three: the files are
# regenerated wholesale on every run, which is deliberate (a box always ends
# up with the current grant shape) but silently discards anything an operator
# put there. Nothing on the box said so, which is what sudoers_banner_lines()
# below fixes — every writer emits the banner, so the warning is where the
# operator is. test/unit/box/test_sudoers_contract.py pins both the banner and
# the three-path allowlist.
#
# The banner text must survive two hostile quoting contexts, so it contains no
# single quotes and no backticks: boxcfg_sudoers_bootstrap_cmd() wraps each
# line in shell single quotes, and setup_and_deploy_box.sh emits its copy from
# an *unquoted* heredoc where backticks would run as command substitutions.
# Command names therefore appear bare (`lager install`, not quoted).

# The example filename sorts after every file Lager owns (lager-bench-json,
# lager-box-config, lagerdata-udev). sudo reads /etc/sudoers.d/ in lexical
# order and the LAST matching rule wins, so a grant there is never narrowed by
# one of Lager's — which is the point of sending operators to it. A dot in the
# name would make sudo skip the file entirely, so the example has none.
_SUDOERS_CONTRACT_LINES = (
    "# Lager writes only the files it owns under /etc/sudoers.d/ and never touches",
    "# any other file in this directory, so keep operator or platform grants in a",
    "# SEPARATE file (for example /etc/sudoers.d/zz-local); those survive every",
    "# Lager run.",
)


def sudoers_banner_lines(managed_by: str) -> List[str]:
    """Comment header for a Lager-managed /etc/sudoers.d/ file. `managed_by`
    is the file-specific lifecycle sentence (which command rewrites or removes
    it); the shared contract paragraph follows it unchanged.

    Returns bare lines with no trailing newlines — callers join them the way
    their transport needs (printf args, heredoc body, pasted snippet)."""
    if "'" in managed_by or "`" in managed_by:
        # Would break the shell quoting at one of the two emit sites; see the
        # contract comment above.
        raise ValueError(f"sudoers banner text must not be quoted: {managed_by!r}")
    return [f"# {managed_by}", *_SUDOERS_CONTRACT_LINES]


# --- Box-config sudoers rule: single source of truth ------------------------
#
# `lager install` and `lager update` write this rule to BOXCFG_SUDOERS_PATH
# so `lager box-config apply` can run apt-get/sysctl/mkdir/chown over
# BatchMode SSH. The rule must name the actual login user: it used to
# hardcode `lagerdata`, so on boxes with a different login user the grant
# never matched — install ended with "Sudoers file installed
# but `sudo -n apt-get` still fails" and every apply needed manual setup.
#
# The username lands inside a root-owned sudoers file, so callers must gate
# interpolation on is_valid_unix_username().
#
# The marker gates rewrites: `lager update`'s probe skips the bootstrap
# entirely when the marker is present and `sudo -n apt-get` works, so any
# change to what this file contains reaches an already-provisioned box only if
# the marker name changes too.
#
# **Deliberately still v2 after the ownership banner was added.** Bumping it
# would rewrite the file on every existing box, and that rewrite needs an
# interactive sudo password — `sudo tee` into /etc/sudoers.d/ is not covered
# by any NOPASSWD grant Lager installs. Charging the whole fleet a password
# prompt to deliver five comment lines is a bad trade, and on a box updated by
# a script with no tty the bootstrap cannot succeed at all, so it would fail
# and warn on every subsequent run. Existing boxes therefore keep the
# banner-less file until they are reinstalled; both generations grant exactly
# the same commands, so nothing depends on which one a box has.
#
# Bump it for a change to the RULE LINES, where a stale generation is a real
# defect. Say so in the changelog when you do — see the note in update.py's
# box-config sudoers step for what a bump costs.
#
# Import the constant rather than writing the path out. install/update used to
# hardcode it in their probes, which meant a bump would have moved the file
# Lager wrote without moving the file it checked for — the rewrite would have
# been skipped everywhere, forever. test_sudoers_contract.py fails on any new
# hardcoded copy.

BOXCFG_SUDOERS_PATH = "/etc/sudoers.d/lager-box-config"
BOXCFG_SUDOERS_MARKER = "/etc/lager/.boxcfg-sudoers-v2"
BOXCFG_SUDOERS_BANNER = sudoers_banner_lines(
    "Managed by lager install and lager update; manual edits are overwritten."
)

# The udev grants have no marker and no update-path writer: only
# setup_and_deploy_box.sh (`lager install`) writes /etc/sudoers.d/lagerdata-udev,
# so this banner reaches an existing box only when someone re-installs it. The
# lifecycle line says `lager install` alone rather than claiming an update path
# that does not exist — `lager update` only chowns the file to root:root.
# The heredoc in setup_and_deploy_box.sh carries a byte-identical copy (it runs
# from shell, with no access to this module); test_sudoers_contract.py pins the
# two together.
UDEV_SUDOERS_BANNER = sudoers_banner_lines(
    "Managed by lager install; manual edits are overwritten."
)

# What lets `lager install` skip its sudo session, and with it the password
# prompt, on a box that already has everything the session installs.
#
# setup_and_deploy_box.sh writes this file LAST in that session. Its content is
# a sha256 of what the session installed: the rendered session script (the udev
# grants, the box-config grants below, the login user, any --corporate-vpn
# rule) plus the helper script. The next install computes the same digest for
# what it WOULD install and skips the session only on a match -- and only if
# `sudo -n` can also run the helper, so a marker that outlived its grants
# (uninstall --all leaves /etc/lager behind by default) skips nothing.
#
# So unlike BOXCFG_SUDOERS_MARKER above, this one needs no bump when a rule
# changes: a changed rule is a changed digest, and costs each box one prompt on
# its next install. The name is versioned for a change to the file's FORMAT.
#
# The shell script cannot import this module and carries the same two
# literals; test_sudoers_contract.py pins them together. `lager update` reads
# neither: it has never needed the session, and asks for no password.
DEPLOY_SUDOERS_MARKER = "/etc/lager/.deploy-sudoers-v1"
ETC_LAGER_PERMS_HELPER = "/usr/local/lib/lager/etc_lager_perms.sh"

# useradd's default charset plus uppercase and dots (both appear in real
# deployments and are harmless in sudoers). Every allowed character is inert
# inside the single-quoted rule strings and sudoers syntax; anything else
# (spaces, quotes, $(), newlines, ...) is refused.
_UNIX_USERNAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*\$?")


def is_valid_unix_username(user: Optional[str]) -> bool:
    """True for plain unix usernames — the gate for interpolating a name
    into sudoers content."""
    return bool(user) and _UNIX_USERNAME_RE.fullmatch(user) is not None


def boxcfg_sudoers_rules(user: str = "lagerdata") -> List[str]:
    """The NOPASSWD rule lines for `lager box-config apply`.

    THE BOX LOGIN USER IS ROOT-EQUIVALENT BY DESIGN. These grants are a
    convenience — they keep provisioning from prompting for a password over
    BatchMode SSH — not a privilege boundary, and they cannot be made into
    one by narrowing individual entries. Three independent paths to root
    exist in what Lager must grant to provision a box at all:

      - `apt-get` runs arbitrary commands as root via its own config
        (`-o APT::Update::Pre-Invoke::=...`), and SETENV widens that further.
        SETENV is required so DEBIAN_FRONTEND=noninteractive propagates and
        package postinst scripts (iptables-persistent, etc.) don't prompt.
      - the lagerdata-udev grants pair `cp /tmp/*.rules /etc/udev/rules.d/`
        with `udevadm control --reload-rules`; udev rules run commands as
        root via `RUN+=`, so deploying them IS root by construction.
      - the same file lets the login user `install` a script from
        world-writable /tmp to a root-owned path and then execute it.

    Path-scoping tee/rm/sysctl (and any future scoping of mkdir/chown) is
    blast-radius hygiene: it keeps a mistake from spreading, and makes an
    audit of this file shorter. It is NOT containment, and describing it that
    way is worse than saying nothing — a reader who sees a tidy list of
    specific commands concludes the account is confined when it is not. This
    docstring used to make exactly that claim.

    Treat the login account as equivalent to root when deciding who may hold
    its SSH key. Confining it would mean replacing the three paths above with
    fixed root-owned wrapper scripts the login user cannot edit; that is a
    real project, not a rule edit.

    Raises ValueError on a non-plain username: callers validate first, so
    this is a backstop that makes a future caller that forgets fail loudly
    instead of interpolating into root-owned sudoers content."""
    if not is_valid_unix_username(user):
        raise ValueError(f"invalid unix username for sudoers rule: {user!r}")
    return [
        f"{user} ALL=(root) NOPASSWD: SETENV: /usr/bin/apt-get",
        f"{user} ALL=(root) NOPASSWD: /bin/mkdir, /bin/chown, "
        "/usr/sbin/sysctl --system, /sbin/sysctl --system, "
        f"/usr/bin/tee {SYSCTL_CONF_PATH}, "
        f"/bin/rm -f {SYSCTL_CONF_PATH}, "
        "/bin/cp /etc/lager/box_config.applied.json /etc/lager/box_config.json",
    ]


def boxcfg_sudoers_lines(user: str = "lagerdata") -> list:
    """Every line of /etc/sudoers.d/lager-box-config: the banner, then the rules.

    The one source of that file's text. Two writers install it, and they must
    install the same thing: boxcfg_sudoers_bootstrap_cmd() below, and the sudo
    session of setup_and_deploy_box.sh, which `lager install` hands
    boxcfg_sudoers_content() so that a fresh box is asked for its password
    once, not once per sudoers file."""
    return BOXCFG_SUDOERS_BANNER + boxcfg_sudoers_rules(user)


def boxcfg_sudoers_content(user: str = "lagerdata") -> str:
    """boxcfg_sudoers_lines() as the text of the file, without a final newline."""
    return "\n".join(boxcfg_sudoers_lines(user))


def boxcfg_sudoers_bootstrap_cmd(user: str = "lagerdata") -> str:
    """One shell command that installs the box-config sudoers rule plus the
    versioned marker file. Used verbatim by `lager install` and
    `lager update`; the manual snippet in sudoers_bootstrap() mirrors it.

    The banner lines are `#` comments, so they are inert to sudoers and to
    `visudo -c` — they exist to tell whoever opens the file on the box that
    Lager rewrites it (see the ownership-contract comment above)."""
    lines = boxcfg_sudoers_lines(user)
    quoted_rules = " ".join(f"'{r}'" for r in lines)
    return (
        f"printf '%s\\n' {quoted_rules} "
        f"| sudo tee {BOXCFG_SUDOERS_PATH} >/dev/null "
        f"&& sudo chmod 440 {BOXCFG_SUDOERS_PATH} "
        f"&& sudo touch {BOXCFG_SUDOERS_MARKER} "
        f"&& sudo chmod 644 {BOXCFG_SUDOERS_MARKER}"
    )


def udev_sudoers_bootstrap(user: str = "lagerdata") -> str:
    """Manual-fix text for a box missing the udev sudoers grant."""
    # Error-path text renderer: must never raise (it runs while composing a
    # failure message). The user comes from local box storage unvalidated
    # (resolve_box_user), so a non-plain name falls back to the historical
    # default rather than being interpolated into a paste-into-root-shell
    # snippet; the operator substitutes their real user.
    if not is_valid_unix_username(user):
        user = "lagerdata"
    banner = "".join(f"  {line}\n" for line in UDEV_SUDOERS_BANNER)
    return (
        "Applying user udev rules needs the passwordless-sudo udev grant that the "
        "box setup script installs. If it's missing (older box), re-run the box "
        "setup/deploy, or add it ONCE on the box:\n"
        "\n"
        "  sudo tee /etc/sudoers.d/lagerdata-udev >/dev/null <<'SUDOERS'\n"
        + banner
        # Granted by name, not by glob: sudo-rs rejects a wildcard in a
        # command argument and refuses the whole file (#313), so pasting a
        # globbed rule would leave the operator with an invalid sudoers file
        # on exactly the newer Ubuntu where they are most likely to need this
        # text. UDEV_RULES_FILENAME is the only file this grant has to cover.
        + f"  {user} ALL=(ALL) NOPASSWD: /bin/cp {_UDEV_TMP_PATH} {UDEV_RULES_DIR}\n"
        f"  {user} ALL=(ALL) NOPASSWD: /bin/chmod 644 {UDEV_RULES_PATH}\n"
        f"  {user} ALL=(ALL) NOPASSWD: /usr/bin/udevadm control --reload-rules\n"
        f"  {user} ALL=(ALL) NOPASSWD: /usr/bin/udevadm trigger\n"
        "  SUDOERS\n"
        "  sudo chmod 440 /etc/sudoers.d/lagerdata-udev\n"
        "\n"
        "Then re-run `lager box-config apply`."
    )


def sudoers_bootstrap(user: str = "lagerdata") -> str:
    """Manual-fix text for a box missing the box-config sudoers grant."""
    # Same never-raise rule as udev_sudoers_bootstrap: fall back before
    # boxcfg_sudoers_rules so its ValueError backstop can't fire mid-error.
    if not is_valid_unix_username(user):
        user = "lagerdata"
    # Same line list as boxcfg_sudoers_bootstrap_cmd(), banner included, so a
    # hand-pasted file is byte-identical to the one install/update write —
    # otherwise the operator ends up with the grants but not the warning.
    lines = BOXCFG_SUDOERS_BANNER + boxcfg_sudoers_rules(user)
    printf_args = "".join(f"    '{line}' \\\n" for line in lines)
    return (
        "Box-config apply needs passwordless sudo for a small set of commands. "
        "Run this ONCE on the box (you'll be prompted for the sudo password "
        "the one time):\n"
        "\n"
        "  printf '%s\\n' \\\n"
        + printf_args
        + f"    | sudo tee {BOXCFG_SUDOERS_PATH} >/dev/null\n"
        f"  sudo chmod 440 {BOXCFG_SUDOERS_PATH}\n"
        f"  sudo touch {BOXCFG_SUDOERS_MARKER} && sudo chmod 644 {BOXCFG_SUDOERS_MARKER}\n"
        "\n"
        "Then re-run `lager box-config apply`.\n"
        "\n"
        f"These grants make the {user} account root-equivalent, by design: "
        "`apt-get` can run arbitrary commands as root through its own config, "
        "and SETENV on it is required so `DEBIAN_FRONTEND=noninteractive` "
        "propagates and package postinst scripts (iptables-persistent, etc.) "
        "don't prompt. Path-scoping on tee/rm/sysctl limits blast radius; it "
        "is not a privilege boundary. Provisioning a box needs root, so treat "
        f"anyone holding the {user} SSH key as holding root on this box."
    )

_SUDO_BASE_TEXT = "passwordless sudo is not configured on the box for the apply commands."


@dataclass
class HostOpResult:
    ok: bool
    action: str
    message: str = ""
    manual_fix: Optional[str] = None


def apt_install(
    box_ip: str,
    packages: List[str],
    *,
    ssh_runner: Optional[SshRunner] = None,
    user: str = "lagerdata",
) -> HostOpResult:
    """Install the given apt packages on the box host. Idempotent — apt
    skips packages that are already at the requested version. `user` only
    names the login user in the manual-fix bootstrap text on failure."""
    if not packages:
        return HostOpResult(ok=True, action="noop", message="No apt packages configured.")
    runner = ssh_runner or default_ssh_runner
    quoted_pkgs = " ".join(shlex.quote(p) for p in packages)
    cmd = (
        "sudo -n apt-get update -qq && "
        f"sudo -n DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends {quoted_pkgs}"
    )
    rc, _stdout, stderr = runner(box_ip, cmd)
    if rc != 0:
        return HostOpResult(
            ok=False,
            action="failed",
            message=_sudo_or_apt_error(stderr, user),
            manual_fix=f"sudo apt-get install -y {quoted_pkgs}",
        )
    return HostOpResult(
        ok=True,
        action="installed",
        message=f"Installed/verified {len(packages)} apt package(s): " + ", ".join(packages),
    )


# --- Host packages ----------------------------------------------------------
#
# Packages the box HOST needs that a stock Ubuntu install may lack. This is the
# one list: `lager install` hands it to setup_and_deploy_box.sh (which cannot
# import it) and `lager update` installs whatever of it is missing.
#
# bluez: the container has no bluetoothd of its own. bleak inside it talks to
# the HOST's bluetoothd over the mounted /var/run/dbus socket, and the host's
# bluez package is also what ships the D-Bus policy and activation file for
# org.bluez. Ubuntu Desktop has it; Ubuntu Server does not, and there every BLE
# and BluFi command fails with "The name org.bluez was not provided by any
# .service files". A host with no Bluetooth adapter is fine: the unit's
# ConditionPathIsDirectory=/sys/class/bluetooth skips the start quietly.


@dataclass(frozen=True)
class HostPackage:
    name: str
    service: Optional[str] = None  # systemd unit to enable once installed


HOST_APT_PACKAGES = (
    HostPackage("bluez", service="bluetooth"),
)


def host_package_names() -> List[str]:
    return [p.name for p in HOST_APT_PACKAGES]


def host_service_names() -> List[str]:
    return [p.service for p in HOST_APT_PACKAGES if p.service]


def host_packages_manual_fix(packages: List[str], services: List[str]) -> str:
    """The one line an operator runs on the box when Lager could not."""
    parts = []
    if packages:
        parts.append("sudo apt-get install -y " + " ".join(shlex.quote(p) for p in packages))
    for unit in services:
        parts.append(f"sudo systemctl enable --now {shlex.quote(unit)}")
    return " && ".join(parts)


def host_packages_probe_snippet() -> str:
    """Shell lines for `lager update`'s probe. Emits which listed packages are
    not installed and which listed units are not enabled. Needs no sudo, and
    names only what is listed above."""
    pkgs = " ".join(host_package_names())
    units = " ".join(host_service_names())
    return (
        "_lager_missing=''\n"
        f"for _p in {pkgs}; do\n"
        "  dpkg-query -W -f='${Status}' \"$_p\" 2>/dev/null | grep -q 'install ok installed' "
        "|| _lager_missing=\"$_lager_missing $_p\"\n"
        "done\n"
        "echo \"LAGER_PROBE_HOST_PKGS_MISSING=${_lager_missing# }\"\n"
        "_lager_disabled=''\n"
        f"for _u in {units}; do\n"
        "  systemctl is-enabled --quiet \"$_u\" 2>/dev/null "
        "|| _lager_disabled=\"$_lager_disabled $_u\"\n"
        "done\n"
        "echo \"LAGER_PROBE_HOST_SVCS_DISABLED=${_lager_disabled# }\"\n"
    )


def ensure_host_packages(
    box_ip: str,
    missing: List[str],
    disabled: List[str],
    *,
    ssh_runner: Optional[SshRunner] = None,
    user: str = "lagerdata",
) -> HostOpResult:
    """Install the missing listed packages and enable the disabled listed
    units, without ever prompting. Only names on HOST_APT_PACKAGES are acted
    on, so a probe line cannot smuggle anything else in.

    The install rides the box-config `SETENV: /usr/bin/apt-get` grant. Enabling
    a unit needs the `systemctl enable --now <unit>` grant that `lager install`
    writes; a box installed before that grant existed gets the manual fix. A
    fresh bluez install enables and starts its own unit from its postinst, so
    that grant only matters for a unit someone disabled by hand."""
    known_pkgs = set(host_package_names())
    known_units = set(host_service_names())
    missing = [p for p in missing if p in known_pkgs]
    disabled = [u for u in disabled if u in known_units]
    if not missing and not disabled:
        return HostOpResult(ok=True, action="noop", message="Host packages present.")
    runner = ssh_runner or default_ssh_runner
    # A unit whose package is being installed is enabled by that install, and
    # is re-checked below either way.
    units = sorted(set(disabled) | {p.service for p in HOST_APT_PACKAGES
                                    if p.name in missing and p.service})
    manual_fix = host_packages_manual_fix(missing, units)

    if missing:
        result = apt_install(box_ip, missing, ssh_runner=runner, user=user)
        if not result.ok:
            return HostOpResult(ok=False, action="failed", message=result.message,
                                manual_fix=manual_fix)

    still_disabled = []
    for unit in units:
        q = shlex.quote(unit)
        rc, _out, _err = runner(
            box_ip,
            f"systemctl is-enabled --quiet {q} || sudo -n systemctl enable --now {q}")
        if rc != 0:
            still_disabled.append(unit)
    if still_disabled:
        return HostOpResult(
            ok=False,
            action="failed",
            message="could not enable " + ", ".join(still_disabled) + " without a password",
            manual_fix=host_packages_manual_fix([], still_disabled),
        )
    done = []
    if missing:
        done.append("installed " + ", ".join(missing))
    if disabled:
        done.append("enabled " + ", ".join(disabled))
    return HostOpResult(ok=True, action="installed", message="; ".join(done))


# --- CA certificates ----------------------------------------------------------
#
# The host's trust store is what `lager update` itself downloads through: the
# git fetch and the GHCR pull. Upgrading it on every update means a CA the
# distribution has distrusted (the eMudhra key compromise, October 2026) stops
# being trusted on each box's next update, with no hand-run step. apt verifies
# the archive's GPG signatures, not TLS, so the upgrade is sound even while
# the store it replaces still trusts the compromised CA.

# Package lists younger than this are reused rather than refreshed.
CA_LISTS_MAX_AGE_MIN = 360
_APT_LISTS = "/var/lib/apt/lists"
# The distro archives' Release files, mirrors included: apt names a list after
# its URL, so the archive's path (`.../ubuntu/dists/...`) shows in the name.
_DISTRO_LISTS = (
    "\\( -name '*_ubuntu*_InRelease' -o -name '*_debian*_InRelease' "
    "-o -name '*_raspbian*_InRelease' \\)"
)

CA_CERTIFICATES_MANUAL_FIX = (
    "sudo apt-get update && sudo apt-get install -y --only-upgrade ca-certificates"
)


def upgrade_ca_certificates(
    box_ip: str,
    *,
    ssh_runner: Optional[SshRunner] = None,
    user: str = "lagerdata",
) -> HostOpResult:
    """Upgrade the host's ca-certificates package, never prompting. Rides the
    box-config `SETENV: /usr/bin/apt-get` grant, like ensure_host_packages.
    `--only-upgrade` never installs the package on a host that lacks it."""
    runner = ssh_runner or default_ssh_runner
    version = "dpkg-query -W -f='${Version}' ca-certificates 2>/dev/null"
    # Refresh the package lists only when they are older than
    # CA_LISTS_MAX_AGE_MIN. The refresh was most of this step's time on every
    # update (~4 s measured), and Ubuntu's daily apt timer usually keeps the
    # lists fresh anyway; a distrusted CA still drops out within hours.
    # Only the distro's own lists count, since ca-certificates comes from
    # there: a third-party repo refreshed on its own must not stand in for
    # them. Fresh means at least one distro list and none older than the
    # limit; a box whose lists match none of the names just refreshes.
    fresh = (
        f"[ -n \"$(find {_APT_LISTS} -maxdepth 1 {_DISTRO_LISTS} 2>/dev/null)\" ] && "
        f"! find {_APT_LISTS} -maxdepth 1 {_DISTRO_LISTS} "
        f"-mmin +{CA_LISTS_MAX_AGE_MIN} 2>/dev/null | grep -q ."
    )
    cmd = (
        f"_before=$({version}); "
        f"{{ {fresh} || sudo -n apt-get update -qq; }} && "
        "sudo -n DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 "
        "apt-get install -y -qq --only-upgrade ca-certificates >/dev/null && "
        f'echo "LAGER_CA_BEFORE=$_before" && echo "LAGER_CA_AFTER=$({version})"'
    )
    rc, stdout, stderr = runner(box_ip, cmd)
    if rc != 0:
        return HostOpResult(
            ok=False,
            action="failed",
            message=_sudo_or_apt_error(stderr, user),
            manual_fix=CA_CERTIFICATES_MANUAL_FIX,
        )
    seen = {}
    for line in (stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            seen[key.strip()] = value.strip()
    before = seen.get("LAGER_CA_BEFORE", "")
    after = seen.get("LAGER_CA_AFTER", "")
    if before and after and before != after:
        return HostOpResult(ok=True, action="upgraded",
                            message=f"ca-certificates {before} -> {after}")
    return HostOpResult(ok=True, action="noop",
                        message=f"ca-certificates {after or before or 'not installed'}")


def sysctl_apply(
    box_ip: str,
    sysctl: Dict[str, str],
    *,
    conf_path: str = SYSCTL_CONF_PATH,
    ssh_runner: Optional[SshRunner] = None,
    user: str = "lagerdata",
) -> HostOpResult:
    """Write the sysctl conf and run `sysctl --system`. When `sysctl` is
    empty, removes the conf file so the previously-set keys revert to
    defaults on next reboot (and immediately, where the kernel allows it).
    `user` only names the login user in the bootstrap text on failure.
    """
    runner = ssh_runner or default_ssh_runner
    quoted_path = shlex.quote(conf_path)

    if not sysctl:
        cmd = f"sudo -n rm -f {quoted_path} && sudo -n sysctl --system >/dev/null"
        rc, _stdout, stderr = runner(box_ip, cmd)
        if rc != 0:
            return HostOpResult(
                ok=False,
                action="failed",
                message=sudo_error_message(stderr, base_text=_SUDO_BASE_TEXT, bootstrap_text=sudoers_bootstrap(user)),
                manual_fix=f"sudo rm -f {quoted_path} && sudo sysctl --system",
            )
        return HostOpResult(ok=True, action="cleared", message=f"Removed {conf_path}.")

    body = _SYSCTL_HEADER + "".join(f"{k} = {v}\n" for k, v in sorted(sysctl.items()))
    # Pipe content via stdin to `sudo -n tee` so we never expand sysctl values
    # inline in a shell command (a stray $ or backtick in a value would
    # otherwise be expanded by the remote shell).
    cmd = f"sudo -n tee {quoted_path} >/dev/null && sudo -n sysctl --system >/dev/null"
    rc, _stdout, stderr = runner(box_ip, cmd, stdin=body)
    if rc != 0:
        return HostOpResult(
            ok=False,
            action="failed",
            message=sudo_error_message(stderr, base_text=_SUDO_BASE_TEXT, bootstrap_text=sudoers_bootstrap(user)),
            manual_fix=(
                f"printf '%s' {shlex.quote(body)} | sudo tee {quoted_path} "
                "&& sudo sysctl --system"
            ),
        )
    return HostOpResult(
        ok=True,
        action="applied",
        message=f"Wrote {len(sysctl)} sysctl key(s) to {conf_path} and reloaded.",
    )


def render_udev_rules_file(rules: List[Dict[str, object]]) -> str:
    """Render the .rules file body from a list of rule dicts (as stored in
    box_config.json's `udev_rules`). Kept in sync with
    box/lager/box_config/config.py::UdevRule.to_rule_lines — the box module
    isn't importable host-side, so the rendering is intentionally duplicated
    here and pinned by a unit test."""
    body = _UDEV_HEADER
    for r in rules:
        vid = str(r.get("vid", ""))
        pid = str(r.get("pid", ""))
        mode = str(r.get("mode", "0660"))
        body += f"# vid:pid {vid}:{pid} (added via `lager box-config udev`)\n"
        body += (
            f'SUBSYSTEM=="usb", ATTRS{{idVendor}}=="{vid}", '
            f'ATTRS{{idProduct}}=="{pid}", MODE="{mode}", GROUP="lager"\n'
        )
        if bool(r.get("block", False)):
            # The disk node of a USB stick holding an ID net's file.
            body += (
                f'SUBSYSTEM=="block", ATTRS{{idVendor}}=="{vid}", '
                f'ATTRS{{idProduct}}=="{pid}", MODE="{mode}", GROUP="lager"\n'
            )
        if bool(r.get("usbtmc", False)):
            body += (
                f'ACTION=="bind", SUBSYSTEM=="usb", DRIVER=="usbtmc", '
                f'ATTRS{{idVendor}}=="{vid}", ATTRS{{idProduct}}=="{pid}", '
                f"RUN+=\"/bin/sh -c 'echo %k > /sys/bus/usb/drivers/usbtmc/unbind "
                f"2>/dev/null || true'\"\n"
            )
    return body


def udev_apply(
    box_ip: str,
    rules: List[Dict[str, object]],
    *,
    ssh_runner: Optional[SshRunner] = None,
    user: str = "lagerdata",
) -> HostOpResult:
    """Install the user udev rules file on the box host and reload udev.

    The rendered file is written to /tmp (no sudo — /tmp is user-writable),
    then copied into /etc/udev/rules.d via the pre-provisioned passwordless
    sudo grant, and udev is reloaded + retriggered so existing device nodes
    pick up the new MODE. When `rules` is empty we still write a header-only
    file and retrigger, which reverts previously-granted device permissions
    (no `rm` permission is needed this way).
    """
    runner = ssh_runner or default_ssh_runner
    body = render_udev_rules_file(rules)
    quoted_tmp = shlex.quote(_UDEV_TMP_PATH)
    quoted_path = shlex.quote(UDEV_RULES_PATH)
    # tee writes our stdin to /tmp; the rest run under the udev sudoers grant.
    # Absolute binary paths so they match the NOPASSWD command specs exactly.
    cmd = (
        f"tee {quoted_tmp} >/dev/null && "
        f"sudo -n /bin/cp {quoted_tmp} {shlex.quote(UDEV_RULES_DIR)} && "
        f"sudo -n /bin/chmod 644 {quoted_path} && "
        f"sudo -n /usr/bin/udevadm control --reload-rules && "
        f"sudo -n /usr/bin/udevadm trigger"
    )
    rc, _stdout, stderr = runner(box_ip, cmd, stdin=body)
    if rc != 0:
        return HostOpResult(
            ok=False,
            action="failed",
            message=sudo_error_message(
                stderr, base_text=_SUDO_BASE_TEXT, bootstrap_text=udev_sudoers_bootstrap(user)
            ),
            manual_fix=(
                f"printf '%s' {shlex.quote(body)} | sudo tee {quoted_path} >/dev/null "
                f"&& sudo chmod 644 {quoted_path} "
                "&& sudo udevadm control --reload-rules && sudo udevadm trigger"
            ),
        )
    if not rules:
        return HostOpResult(ok=True, action="cleared", message=f"Cleared {UDEV_RULES_PATH}.")
    return HostOpResult(
        ok=True,
        action="applied",
        message=(
            f"Installed {len(rules)} udev rule(s) to {UDEV_RULES_PATH} and reloaded udev."
        ),
    )


def _sudo_or_apt_error(stderr: str, user: str = "lagerdata") -> str:
    err = (stderr or "").strip()
    low = err.lower()
    if "a password is required" in low or low.startswith("sudo:"):
        return sudo_error_message(stderr, base_text=_SUDO_BASE_TEXT, bootstrap_text=sudoers_bootstrap(user))
    if "unable to locate package" in low or "has no installation candidate" in low:
        # apt failed for a real reason — package name typo, missing repo, etc.
        # The bootstrap message would only confuse the user.
        return f"apt-get failed: {err}"
    return sudo_error_message(stderr, base_text=_SUDO_BASE_TEXT, bootstrap_text=sudoers_bootstrap(user))
