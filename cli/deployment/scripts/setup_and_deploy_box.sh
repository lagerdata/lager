#!/bin/bash
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0


# setup_and_deploy_box.sh
# One-command setup and deployment for Lager boxes
#
# This script handles the complete box setup process:
#   1. SSH key configuration (passwordless access)
#   2. Sudo configuration (passwordless udev management)
#   3. Box code deployment (git sparse-checkout via HTTPS)
#   4. J-Link installation (optional, if available)
#   5. PicoTech SDK (optional; PicoScope drivers and headers)
#   6. Docker container startup
#   7. Post-deployment verification
#
# Uses HTTPS for git operations (no authentication needed for public repo).
#
# Usage: ./setup_and_deploy_box.sh <box-ip> [OPTIONS]
#
# Options:
#   --user <username>     Box username (default: lagerdata)
#   --version <version>   Release tag (e.g. v0.15.0) or git branch to deploy (default: main)
#   --fork <owner/repo>   Deploy --version from a public GitHub fork instead of lagerdata/lager
#   --skip-jlink          Skip J-Link installation even if available
#   --skip-picoscope      Skip PicoScope 7 SDK installation
#   --skip-verify         Skip post-deployment verification
#   --help                Show this help message
#
# Examples:
#   ./setup_and_deploy_box.sh <BOX_IP>
#   ./setup_and_deploy_box.sh <BOX_IP> --version staging
#   ./setup_and_deploy_box.sh <BOX_IP> --version v0.15.0
#   ./setup_and_deploy_box.sh <BOX_IP> --user pi
#   ./setup_and_deploy_box.sh <BOX_IP> --skip-jlink
#   ./setup_and_deploy_box.sh <BOX_IP> --skip-picoscope

set -e

# Color definitions
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m' # No Color

# Default values
BOX_USER="lagerdata"
SKIP_JLINK=false
SKIP_PICOSCOPE=false
# --with-usb202 / --without-usb202: 1 or 0 when given, empty to keep the
# box's own choice (the /etc/lager/with_usb202 marker start_box.sh keeps).
WITH_USB202_ARG=""
SKIP_VERIFY=false
BOX_IP=""
VPN_INTERFACE=""
GIT_VERSION="main"

# Optional J-Link version pin. Empty (the default) downloads SEGGER's
# floating "latest" .deb at ``JLink_Linux_x86_64.deb``. Pass an explicit
# SEGGER version (e.g. ``--jlink-version V832``) when you need to
# reproduce a specific build — the script then fetches
# ``JLink_Linux_<VERSION>_<arch>.deb`` instead.
JLINK_VERSION=""

# Pinned buildx version for the official-binary fallback when the box's distro
# packages don't provide a working `docker buildx` (the box image is built with
# BuildKit, which requires the buildx plugin).
BUILDX_VERSION="v0.35.0"
# The sha256 of each architecture's binary, from the checksums.txt that the
# buildx release publishes beside it. The sudo session refuses a download that
# does not match, and an architecture with no digest here. Bump them together
# with BUILDX_VERSION.
BUILDX_SHA256_AMD64="d41ece72044243b4f58b343441ae37446d9c29a7d6b5e11c61847bbcf8f7dfda"
BUILDX_SHA256_ARM64="c4248d6cbc4a619a7e0b4609c11e509ad4ac0b475e1c64817c0ac20c5d90c766"
BUILDX_SHA256_ARM_V7="e1fe67cbe2d5a7b242e5f732a9708e6abaa6d19d717e65bfbd1d13baa8669d1f"
BUILDX_SHA256_ARM_V6="5938b81dc6203361bb984e961fc0afbcdc2bf05c5a666ec093ea99e612de616c"

# The PicoTech SDK: what STEP 4.5 checks for, and what the sudo session
# installs (see STEP 4.5 for the packages and the repository).
# PICOSCOPE_HEADERS_CHECK exits 0 when build.rs has at least one family to
# build. Keep its rule identical to `picotech_headers_present` in
# box/oscilloscope_daemon.sh; a test runs both over the same trees and compares.
PICOSCOPE_PACKAGES="libps2000 libps2000a libps3000a libps4000a libps5000a libps6000a libpsospa"
PICOSCOPE_HEADERS_CHECK='i=/opt/picoscope/include; for h in libps2000/ps2000.h libps2000a/ps2000aApi.h libps4000a/ps4000aApi.h libps5000a/ps5000aApi.h; do [ -f "$i/$h" ] && exit 0; done; [ -f "$i/libps3000a/ps3000aApi.h" ] || exit 1; for d in libps3000a libps4000a libps5000a libps6000a libpsospa; do [ -f "$i/$d/PicoConnectProbes.h" ] && exit 0; done; exit 1'

# Pre-built box image published on every release tag by
# .github/workflows/box-image-publish.yml. Pulling it replaces an on-box
# `docker build`, which an install often pays in full: a pulled install and
# `lager uninstall` both prune the builder cache, so the next build starts cold.
BOX_IMAGE_REGISTRY="ghcr.io/lagerdata/lager-box"

# ON by default here, unlike `lager update`. The reason update stays off -- a
# pull loses to a warm layer cache on a code-only update -- cannot apply to an
# install, whose cache is always cold. Every miss falls back to the local
# build, so the worst case is what this script has always done.
#
# The DEFAULT differs between the two commands on purpose. The VOCABULARY must
# not. `lager update` reads this variable as an opt-IN: 1, true or yes in any
# letter case turns its pull on, and every other value leaves it off. This
# script starts from on, so it applies that same rule in reverse -- a value
# outside that set turns the pre-built image off. Before this, =false left the
# install pull ON while turning the update pull OFF: one spelling, opposite
# meanings in the two commands. Unset still leaves each command's own default.
# --no-pull and --pull below override whatever this resolves to.
# --- BEGIN image pull vocabulary (extracted verbatim by test/unit/cli/test_deploy_box_image_ref.py) ---
if [ -n "${LAGER_BOX_IMAGE_PULL:-}" ]; then
    case "$(printf '%s' "$LAGER_BOX_IMAGE_PULL" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes) BOX_IMAGE_PULL=1 ;;
        *)          BOX_IMAGE_PULL=0 ;;
    esac
else
    BOX_IMAGE_PULL=1
fi
# --- END image pull vocabulary ---

# Set at version-resolution time below, and only for a release tag.
BOX_IMAGE_TAG_REF=""

# Script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Default values for firewall
SKIP_FIREWALL=false
SKIP_ADD_BOX=false
CORPORATE_VPN=""

# Parse arguments
show_help() {
    echo "Usage: $0 <box-ip> [OPTIONS]"
    echo ""
    echo "One-command setup and deployment for Lager boxes"
    echo ""
    echo "Arguments:"
    echo "  box-ip                IP address of the box (required)"
    echo ""
    echo "Options:"
    echo "  --user <username>     Box username (default: lagerdata)"
    echo "  --version <version>   Release tag (e.g. v0.15.0) or git branch (default: main)"
    echo "  --fork <owner/repo>   Deploy --version from a public GitHub fork (always builds on the box)"
    echo "  --vpn <interface>     VPN interface to bind to (e.g., tun0, ppp0)"
    echo "                        If not specified, auto-detects Tailscale/WireGuard"
    echo "  --corporate-vpn <iface> Corporate VPN interface for firewall (e.g., tun0)"
    echo "  --skip-firewall       Skip firewall configuration"
    echo "  --install-jlink       Interactively download and install J-Link (requires license acceptance)"
    echo "  --skip-jlink          Skip J-Link installation even if available"
    echo "  --jlink-version <ver> Pin J-Link to a specific SEGGER version (default: latest)"
    echo "  --skip-picoscope      Skip PicoScope 7 SDK installation"
    echo "  --skip-verify         Skip post-deployment verification"
    echo "  --pull                Use the pre-built box image for a release tag (default)"
    echo "  --no-pull             Always build the box image on the box"
    echo "  --with-usb202         Build the MCC USB-202 library into the box image and keep it"
    echo "                        on later installs and updates (always builds on the box)"
    echo "  --without-usb202      Leave the MCC USB-202 library out from now on (the default)"
    echo "  --skip-add-box        Skip prompt to add box to .lager config"
    echo "  --help                Show this help message"
    echo ""
    echo "Examples:"
    echo "  $0 <BOX_IP>"
    echo "  $0 <BOX_IP> --version staging"
    echo "  $0 <BOX_IP> --version v0.15.0"
    echo "  $0 <BOX_IP> --user pi"
    echo "  $0 <BOX_IP> --vpn tun0"
    echo "  $0 <BOX_IP> --corporate-vpn tun0"
    echo "  $0 <BOX_IP> --skip-jlink"
    echo "  $0 <BOX_IP> --skip-picoscope"
    echo "  $0 <BOX_IP> --skip-firewall"
    echo "  $0 <BOX_IP> --version v0.39.1 --no-pull"
    echo ""
}

while [[ $# -gt 0 ]]; do
    case $1 in
        --user)
            BOX_USER="$2"
            shift 2
            ;;
        --sparse)
            # Accepted for backwards compatibility (sparse checkout is now the only mode)
            shift
            ;;
        --version)
            GIT_VERSION="$2"
            shift 2
            ;;
        --fork)
            FORK="$2"
            shift 2
            ;;
        --vpn)
            VPN_INTERFACE="$2"
            shift 2
            ;;
        --corporate-vpn)
            CORPORATE_VPN="$2"
            shift 2
            ;;
        --skip-firewall)
            SKIP_FIREWALL=true
            shift
            ;;
        --install-jlink)
            # Note: J-Link is now installed automatically if not present
            # This flag is kept for backwards compatibility but has no effect
            shift
            ;;
        --skip-jlink)
            SKIP_JLINK=true
            shift
            ;;
        --skip-picoscope)
            SKIP_PICOSCOPE=true
            shift
            ;;
        --jlink-version)
            JLINK_VERSION="$2"
            shift 2
            ;;
        --skip-verify)
            SKIP_VERIFY=true
            shift
            ;;
        --pull)
            BOX_IMAGE_PULL=1
            shift
            ;;
        --no-pull)
            BOX_IMAGE_PULL=0
            shift
            ;;
        --with-usb202)
            WITH_USB202_ARG=1
            shift
            ;;
        --without-usb202)
            WITH_USB202_ARG=0
            shift
            ;;
        --skip-add-box)
            SKIP_ADD_BOX=true
            shift
            ;;
        --help|-h)
            show_help
            exit 0
            ;;
        *)
            if [ -z "$BOX_IP" ]; then
                BOX_IP="$1"
            else
                echo -e "${RED}Error: Unknown argument '$1'${NC}"
                echo ""
                show_help
                exit 1
            fi
            shift
            ;;
    esac
done

if [ -z "$BOX_IP" ]; then
    echo -e "${RED}Error: No box IP provided${NC}"
    echo ""
    show_help
    exit 1
fi

# Determine the git ref for checkout / `git reset --hard`.
# A semver pin (with or without a leading 'v', e.g. 0.18.5 or v0.18.5) resolves
# to the release TAG vX.Y.Z; version branches are deprecated in favour of tags.
# Named branches (main, staging, ...) use origin/<name>.
# A full 40-character commit SHA resolves to itself, so CI can pin a run to the
# commit it checked out rather than to a moving branch (#326). The SHA must be
# reachable from some branch or tag on origin -- the clone/fetch below brings
# every one of those, and a commit reachable from none of them could not be
# deployed by any path here anyway.
# This mirrors resolve_version_ref() in cli/commands/utility/update.py.
#
# The pre-built image ref is computed in the SAME arm of the SAME test, so
# "what has an image" cannot drift from "what has a tag" -- only release tags
# are published, and a branch target must fall through to a local build. The
# normalisation on the next line is what makes the ref exact: the publisher
# stamps org.opencontainers.image.version with the v-prefixed tag, so the
# string built here is also the string start_box.sh asserts the image carries.
# --- BEGIN version resolution (extracted verbatim by test/unit/cli/test_deploy_box_image_ref.py) ---
if [[ "$GIT_VERSION" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+(-(rc|alpha|beta|preview)[0-9]*)?$ ]]; then
    GIT_VERSION="v${GIT_VERSION#v}"
    GIT_REF="$GIT_VERSION"
    BOX_IMAGE_TAG_REF="${BOX_IMAGE_REGISTRY}:${GIT_VERSION}"
elif [[ "$GIT_VERSION" =~ ^[0-9a-fA-F]{40}$ ]]; then
    # A commit is not a release, so no image ref: this arm deliberately leaves
    # BOX_IMAGE_TAG_REF empty and the box builds locally, exactly as a branch does.
    GIT_VERSION="$(printf '%s' "$GIT_VERSION" | tr 'A-F' 'a-f')"
    GIT_REF="$GIT_VERSION"
else
    GIT_REF="origin/$GIT_VERSION"
fi
# --- END version resolution ---

# --fork <owner>/<repo>: deploy GIT_VERSION from a GitHub fork. Mirrors
# resolve_fork_version_ref() in cli/commands/utility/update.py.
#
# `origin` stays lagerdata/lager -- the clone and the tag fetch below are
# unchanged -- and the fork is fetched by URL into refs/lager/fork/, then
# checked out detached. Not a named remote: a `fork/main` beside `origin/main`
# makes a later plain `git checkout main` ambiguous, and a fork tag fetched
# into refs/tags/ would overwrite the real release tag of the same name.
# No pre-built image either: those are built from lagerdata tags only.
#
# The owner/repo and branch are validated rather than escaped: they end up in
# a command run by the box's shell.
# --- BEGIN fork resolution (extracted verbatim by test/unit/cli/test_deploy_box_image_ref.py) ---
GIT_CHECKOUT="$GIT_VERSION"
FORK_URL=""
FORK_FETCH=""
FORK_LS_REF=""
FORK_FETCH_CMD=""
if [ -n "${FORK:-}" ]; then
    if ! [[ "$FORK" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$ ]] \
        || [ "${FORK#*/}" = "." ] || [ "${FORK#*/}" = ".." ]; then
        echo "Error: --fork must be <owner>/<repo>, e.g. octocat/lager (got '$FORK')" >&2
        exit 1
    fi
    if ! [[ "$GIT_VERSION" =~ ^[A-Za-z0-9._/-]+$ ]] || [[ "$GIT_VERSION" == *..* ]]; then
        echo "Error: --version '$GIT_VERSION' is not a branch, tag or commit name this script can fetch from a fork" >&2
        exit 1
    fi
    FORK_URL="https://github.com/${FORK}.git"
    if [[ "$GIT_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-(rc|alpha|beta|preview)[0-9]*)?$ ]]; then
        GIT_REF="refs/lager/fork/tags/${GIT_VERSION}"
        FORK_FETCH="+refs/tags/${GIT_VERSION}:${GIT_REF}"
        FORK_LS_REF="refs/tags/${GIT_VERSION}"
    elif [[ "$GIT_VERSION" =~ ^[0-9a-f]{40}$ ]]; then
        GIT_REF="$GIT_VERSION"
        FORK_FETCH="$GIT_VERSION"
    else
        GIT_REF="refs/lager/fork/heads/${GIT_VERSION}"
        FORK_FETCH="+refs/heads/${GIT_VERSION}:${GIT_REF}"
        FORK_LS_REF="refs/heads/${GIT_VERSION}"
    fi
    GIT_CHECKOUT="--detach ${GIT_REF}"
    # No --filter: origin is the clone's only promisor, so a fork-only blob
    # must arrive in this fetch or a later lazy fetch would ask lagerdata for it.
    FORK_FETCH_CMD="GIT_TERMINAL_PROMPT=0 git fetch --force --no-tags ${FORK_URL} ${FORK_FETCH} && "
    BOX_IMAGE_TAG_REF=""
    BOX_IMAGE_PULL=0
fi
# --- END fork resolution ---

# Print header
echo ""
echo -e "${BOLD}=========================================${NC}"
echo -e "${BOLD}  Lager Box Setup & Deployment${NC}"
echo -e "${BOLD}=========================================${NC}"
echo ""
echo -e "${BLUE}Box:${NC} ${BOX_USER}@${BOX_IP}"
echo -e "${BLUE}Method:${NC}  sparse-checkout (git over HTTPS)"
echo -e "${BLUE}Version:${NC} ${GIT_VERSION}"
echo -e "${BLUE}Time:${NC}    $(date '+%Y-%m-%d %H:%M:%S')"
echo ""

# Step counter
TOTAL_STEPS=9
CURRENT_STEP=0

print_step() {
    CURRENT_STEP=$((CURRENT_STEP + 1))
    echo ""
    echo -e "${BOLD}${BLUE}[${CURRENT_STEP}/${TOTAL_STEPS}] $1${NC}"
    echo "----------------------------------------"
}

print_success() {
    echo -e "${GREEN}[OK] $1${NC}"
}

print_warning() {
    echo -e "${YELLOW}[WARN] $1${NC}"
}

print_error() {
    echo -e "${RED}[ERROR] $1${NC}"
}

print_info() {
    echo -e "${BLUE}[INFO] $1${NC}"
}

# Something the operator should read that is not a problem. `lager install`'s
# progress view shows these lines; [INFO] lines go only to its log.
print_note() {
    echo -e "[NOTE] $1"
}

# `lager install` without --verbose shows a progress bar in place of this
# output, and sets LAGER_DEPLOY_PROGRESS=1. Between these markers ssh may ask
# for a password on the terminal itself, so the bar stops redrawing there.
interactive_begin() {
    if [ "${LAGER_DEPLOY_PROGRESS:-}" = "1" ]; then echo "@@lager:interactive-begin"; fi
}
interactive_end() {
    if [ "${LAGER_DEPLOY_PROGRESS:-}" = "1" ]; then echo "@@lager:interactive-end"; fi
}

# --- BEGIN image digest resolution (extracted verbatim by test/unit/cli/test_deploy_box_image_ref.py) ---
# Resolve a GHCR tag reference to an immutable sha256 digest, printed on stdout.
# Non-zero on every failure, and the caller then simply does not pass
# LAGER_BOX_IMAGE -- the box builds, exactly as it always has.
#
# Pulling by digest rather than by tag is what makes the install reproducible.
# A tag is mutable: between deciding to pull and pulling it can move, so two
# boxes installed minutes apart can legitimately end up running different bytes
# with nothing on either box recording which.
#
# This runs on the OPERATOR's machine, not the box, which is deliberate. It
# mirrors `lager update` (resolve here, pull there), it doubles as the
# reachability test that decides whether to attempt a pull at all, and it keeps
# every HTTP dependency off the box -- start_box.sh needs nothing but docker.
#
# The ANONYMOUS token flow is also deliberate. The package is public, and
# authenticating with the operator's own credentials would make a package that
# boxes cannot read appear to work perfectly here.
#
# The Accept list is copied from _MANIFEST_ACCEPT in
# cli/commands/utility/update.py: sending the wrong Accept can make a registry
# hand back a CONVERTED manifest, whose digest is not the one docker resolves
# on the box -- the pull would then miss on a digest we ourselves published.
#
# Timeouts are tight (3s connect / 8s total) for the same reason update's are.
# On a restricted network where ghcr.io black-holes rather than refusing, a
# generous timeout would be paid on EVERY install before falling back, turning
# a speedup into a regression at exactly the sites least able to absorb one.
resolve_box_image_digest() {
    local ref="$1"
    local repo tag repo_path token headers digest
    local accept="application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json"

    # No wget fallback on purpose. The buildx step's curl-or-wget dance exists
    # because it runs on the box; this runs on the operator's machine, where
    # curl is universal. One clean branch beats a second fiddly transport when
    # the alternative is just "build like we always did".
    command -v curl >/dev/null 2>&1 || { echo "curl not found" >&2; return 1; }

    repo="${ref%:*}"
    tag="${ref##*:}"
    repo_path="${repo#*/}"

    token=$(curl -sS --connect-timeout 3 --max-time 8 \
        "https://ghcr.io/token?service=ghcr.io&scope=repository:${repo_path}:pull" 2>/dev/null \
        | sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
    [ -n "$token" ] || { echo "no registry token" >&2; return 1; }

    headers=$(curl -sS -I --connect-timeout 3 --max-time 8 \
        -H "Authorization: Bearer ${token}" -H "Accept: ${accept}" \
        "https://ghcr.io/v2/${repo_path}/manifests/${tag}" 2>/dev/null) || {
        echo "registry unreachable" >&2
        return 1
    }

    # tolower() is POSIX awk; gawk's IGNORECASE is not available on macOS awk,
    # and the operator's machine is as often a Mac as a Linux runner.
    digest=$(printf '%s' "$headers" | tr -d '\r' \
        | awk -F': ' 'tolower($1)=="docker-content-digest"{print $2}')

    case "$digest" in
        sha256:*) printf '%s\n' "$digest" ;;
        *) echo "no content digest (tag not published?)" >&2; return 1 ;;
    esac
}
# --- END image digest resolution ---

# SSH connection multiplexing configuration
# Reuses a single TCP connection for all SSH commands,
# preventing connection reset issues over VPN
EXISTING_CM=$(ssh -G "${BOX_USER}@${BOX_IP}" 2>/dev/null | awk '/^controlmaster /{print $2}')
if [ "$EXISTING_CM" = "auto" ] || [ "$EXISTING_CM" = "yes" ] || [ "$EXISTING_CM" = "autoask" ]; then
    # Existing SSH config already provides ControlMaster — just add keepalive options
    SSH_OPTS="-o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ConnectTimeout=10"
    SCP_OPTS=""
    LAGER_OWN_MASTER=false
else
    # No existing multiplexing — set up our own
    CONTROL_DIR="$HOME/.lager_cache/ssh_control"
    mkdir -p "$CONTROL_DIR"
    CONTROL_PATH="${CONTROL_DIR}/deploy-${BOX_IP}"
    SSH_OPTS="-o ControlMaster=auto -o ControlPath=${CONTROL_PATH} -o ControlPersist=10m -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ConnectTimeout=10"
    SCP_OPTS="-o ControlPath=${CONTROL_PATH}"
    LAGER_OWN_MASTER=true
fi

# --- BEGIN ssh stderr capture (extracted verbatim by test/unit/cli/test_docker_install_diagnosis.py) ---
# Wrapper for ssh -t that includes multiplexing and suppresses
# "Shared connection to X closed." noise from pseudo-terminal sessions.
#
# The filter runs AFTER the session, over a captured file. It used to be a
# process substitution -- `2> >(grep -v ... >&2)` -- and bash does not wait for
# a substituted process, so ssh's own diagnostics ("Permission denied",
# "Connection refused", a failed host-key check) were emitted whenever grep
# next happened to be scheduled, which could be after the caller had already
# printed its own failure message. Measured against a stub ssh that fails
# immediately: 26 of 200 runs put the real error AFTER the caller's generic
# "[ERROR] Failed to install Docker" line, and that is precisely the pairing
# an operator has to read together. Capturing and filtering in order makes the
# sequence deterministic.
#
# ONE capture file for the whole run, truncated per call -- not one mktemp per
# call. Per-call allocation gave a path that runs a dozen times a new way to
# fail: under `set -e` a failed mktemp aborts the deploy AT THE ASSIGNMENT,
# before ssh runs, leaving mktemp's own message and nothing else -- the
# unexplained abort this wrapper exists to prevent. It also leaked, because
# `rm -f` sat after the ssh call with nothing guarding it, so a Ctrl-C during
# any session left the file behind -- and this script runs for half an hour.
# Creating it once, here, reports that failure where it can be explained, and
# the EXIT trap below covers every ordinary exit including Ctrl-C (bash runs
# EXIT traps on SIGINT). A SIGKILL cannot be trapped by anything -- `lager
# install` kills this script at its 1800s timeout -- so that one path still
# leaves a single file in TMPDIR.
#
# mktemp gives the file mode 0600. It holds ssh's own diagnostics and never a
# credential: ssh prompts on /dev/tty and sudo prompts on the remote pty, so
# neither ever reaches this stream.
#
# What this filter sees is ssh's LOCAL stderr. `-t` allocates a pty ONLY when
# stdin is a terminal; when it does, the remote command's stdout and stderr are
# merged onto the session and arrive on ssh's STDOUT, so remote error text
# never passes through here. When stdin is NOT a terminal -- CI runs this way,
# and ssh says so ("Pseudo-terminal will not be allocated") -- there is no pty
# and the remote command's stderr does arrive here. The ordering above still
# holds in that case, because the remote text and the STEP FAILED line are then
# on the same deferred stream; what is lost is liveness. Deferring also holds
# back ssh's own MID-session messages, notably the ServerAliveInterval timeout
# that reports a stalled link. That is a known trade for deterministic
# ordering, not an oversight.
SSH_ERR_FILE=$(mktemp "${TMPDIR:-/tmp}/lager-ssh-stderr.XXXXXX") || {
    print_error "Could not create a temporary file in ${TMPDIR:-/tmp}"
    echo "  The deploy captures ssh's error output there. Check that the"
    echo "  directory exists and is writable, or point TMPDIR at one that is."
    exit 1
}

# A syntax error ends the script with the status of the last command that
# ran, and with this trap installed that is the trap's own: 0. bash prints the
# error and the install reported success over a box it never started (seen
# when the script file changed while it ran). So the last line of the script
# sets DEPLOY_FINISHED, and an exit that claims success without it fails.
DEPLOY_FINISHED=""
deploy_exit_check() {  # $1: the status the script is exiting with
    if [ "$1" = "0" ] && [ -z "$DEPLOY_FINISHED" ]; then
        print_error "The deploy stopped before its end (see the bash error above), so the box is not fully deployed. Run the install again."
        exit 1
    fi
}
cleanup_run() {  # $1: the exit status, when a replacing trap passes it on
    local rc="${1:-$?}"
    rm -f "$SSH_ERR_FILE"
    deploy_exit_check "$rc"
}
trap cleanup_run EXIT

ssh_t() {
    local rc=0
    : > "$SSH_ERR_FILE"
    ssh -t $SSH_OPTS "$@" 2>"$SSH_ERR_FILE" || rc=$?
    # grep exits 1 when nothing matches, which is the ordinary case (an empty
    # or fully-filtered stderr); that must not become ssh_t's status. -a
    # because one NUL byte in the captured stream makes grep call the file
    # binary and print "Binary file <path> matches" INSTEAD of the error --
    # the line the operator needed, replaced by a path the trap then deletes.
    grep -av "onnection to .* closed\." "$SSH_ERR_FILE" >&2 || true
    return $rc
}
# --- END ssh stderr capture ---

# Pre-flight checks
echo -e "${BOLD}Pre-flight checks...${NC}"
echo ""

# Check if SSH is available
if ! command -v ssh &> /dev/null; then
    print_error "ssh is not installed"
    exit 1
fi
print_success "ssh is installed"

# Check if we can reach the box (basic connectivity)
print_info "Testing basic connectivity to ${BOX_IP}..."
if ! ping -c 1 -W 2 "${BOX_IP}" &> /dev/null; then
    print_warning "Cannot ping ${BOX_IP} - but will continue (ping may be blocked)"
else
    print_success "Box is reachable"
fi

# =============================================================================
# STEP 1: SSH Key Setup + connection multiplexing
#
# MUST run here, before the git/docker/buildx/DNS steps below: each of those
# opens its own ssh/scp connection, so on a brand-new box with no key installed
# yet they would prompt for the box password every single time (the "entered it
# ~10 times" symptom). Installing the lager_box key and SSH config entry up
# front means exactly ONE password prompt for the whole install; everything
# after is key-based.
# =============================================================================
print_step "Checking SSH Access"

KEY_FILE="$HOME/.ssh/lager_box"
NEEDS_SSH_SETUP=false

# The identity every ssh/scp below offers, folded into SSH_OPTS/SCP_OPTS at the
# end of this step. ~/.ssh/lager_box is not one of ssh's default identity
# filenames, so without an explicit -i it is never tried — and on a box where
# it is the only authorized key, every command in this script fails. Empty
# means "offer ssh's own defaults", which is what a box authorized by the
# operator's own key needs: -i REPLACES the default identity list rather than
# adding to it, so an unconditional -i would lock such a box out.
IDENTITY_OPT=""

# Check if we already have passwordless access.
#
# ControlPath=none / ControlMaster=no: BatchMode blocks password prompts but
# does NOT bypass connection multiplexing — with a live master (the user's
# own ControlMaster, or one left by the CLI's password-authenticated
# connectivity check) this test rides the already-authenticated connection
# and false-positives, so key setup is silently skipped and every later
# BatchMode operation (`lager update`, probes) fails with "Permission
# denied". Force a genuinely fresh connection so the test exercises key
# authentication for real.
# Ask the box whether the lager_box key is in its authorized_keys.
#
# NOT "can this machine reach the box" — those differ whenever the operator
# has a key of their own, and an ssh_config `Host *` IdentityFile gives one
# for EVERY host. This step used to ask the second question in place of the
# first, so on such a machine it printed "Passwordless SSH already
# configured" and then never generated, copied, or registered the key that
# every later lager command depends on. The install completed, reported
# success, and left the box without a lager_box key.
#
# `-i` does not narrow ssh to the key it names, and neither does
# IdentitiesOnly=yes — that excludes the agent and ssh's default filenames,
# but ssh_config identities are still offered. No authentication attempt can
# answer this; only the file can. Match the base64 blob rather than the
# comment, because comments differ between the name a key was generated with
# and the name a key manager renders it under. The blob is [A-Za-z0-9+/=]
# only, so it is safe to single-quote into the remote shell.
KEY_BLOB=""
if [ -f "$KEY_FILE.pub" ]; then
    KEY_BLOB=$(awk '{print $2}' "$KEY_FILE.pub" 2>/dev/null || true)
fi

# A box whose SSH keys a control plane manages (`lager install` asks it, as
# `lager update` does, and sets LAGER_BOX_KEYS_MANAGED=1) gets no key of
# lager's: one appended here is a credential the control plane never granted,
# which its next sweep removes and the next install puts back, and the key
# directory it would be registered in is the control plane's. The deploy uses
# the identity that reached the box: LAGER_SSH_IDENTITY, a key path, or empty
# for ssh's own defaults.
BOX_KEYS_MANAGED="${LAGER_BOX_KEYS_MANAGED:-}"

print_info "Testing existing SSH configuration..."
if [ "$BOX_KEYS_MANAGED" = "1" ]; then
    if [ -n "${LAGER_SSH_IDENTITY:-}" ]; then
        IDENTITY_OPT="-i ${LAGER_SSH_IDENTITY}"
    fi
    print_info "This box's SSH keys are managed by a control plane: using the key that reached it, and installing none"
elif [ -n "$KEY_BLOB" ] && ssh -o BatchMode=yes -o ConnectTimeout=5 -o ControlPath=none -o ControlMaster=no "${BOX_USER}@${BOX_IP}" "grep -qF '$KEY_BLOB' ~/.ssh/authorized_keys" 2>/dev/null; then
    IDENTITY_OPT="-i $KEY_FILE"
    print_success "lager_box key already authorized (${KEY_FILE})"
else
    print_info "lager_box key not authorized on this box - setting it up now"
    NEEDS_SSH_SETUP=true
fi

if [ "$NEEDS_SSH_SETUP" = true ]; then
    echo ""
    echo -e "${BOLD}Setting up SSH access...${NC}"
    echo ""

    # Check if key already exists
    if [ -f "$KEY_FILE" ]; then
        print_success "SSH key already exists at $KEY_FILE"
    else
        print_info "Generating SSH key pair..."
        ssh-keygen -t ed25519 -f "$KEY_FILE" -N "" -C "lager-box-access"
        print_success "SSH key generated"
    fi
    echo ""

    # Copy public key to box
    print_info "Copying public key to box..."
    echo "You will be prompted for your box password ONE TIME:"
    echo ""

    interactive_begin
    cat "$KEY_FILE.pub" | ssh "$BOX_USER@$BOX_IP" "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys"
    KEY_COPY_RC=$?
    interactive_end

    if [ $KEY_COPY_RC -eq 0 ]; then
        echo ""
        print_success "Public key copied successfully"
    else
        echo ""
        print_error "Failed to copy public key. Please check your password and try again."
        exit 1
    fi

    # The key just installed is the one every later command offers.
    #
    # This step used to also write a `Host <ip>` block into ~/.ssh/config, and
    # that is deliberately gone. Two reasons. It does not last: ~/.ssh/config
    # is commonly generated by something else (a config manager, an ssh-config
    # tool), and the next rebuild deletes the block — taking with it the only
    # thing telling ssh which identity to present, so working boxes start
    # failing with "Permission denied (publickey)" for no visible reason. And
    # it was not narrow: the block set StrictHostKeyChecking=no plus
    # UserKnownHostsFile=/dev/null, permanently disabling host-key
    # verification for that box, and ProxyCommand none, breaking access
    # through a jump host. Passing -i per command has neither problem.
    IDENTITY_OPT="-i $KEY_FILE"

    # Test connection
    echo ""
    print_info "Testing passwordless connection..."
    # ${BOX_USER}@ explicitly: this test used to name the IP alone and relied
    # on the config block above for the username.
    if ssh $IDENTITY_OPT -o BatchMode=yes -o ConnectTimeout=5 "${BOX_USER}@${BOX_IP}" "echo 'Connection successful'" 2>/dev/null; then
        print_success "Passwordless SSH access configured successfully!"
    else
        print_warning "Connection test failed. You may need to manually verify the setup."
    fi
fi

# Every ssh/scp from here on offers the identity settled above.
if [ -n "$IDENTITY_OPT" ]; then
    SSH_OPTS="$IDENTITY_OPT $SSH_OPTS"
    SCP_OPTS="$IDENTITY_OPT $SCP_OPTS"
fi

# =============================================================================
# Establish SSH Connection Multiplexing
# =============================================================================
if [ "$LAGER_OWN_MASTER" = true ]; then
    # Clean up any stale control socket from a previous run
    ssh -O exit -o ControlPath="${CONTROL_PATH}" "${BOX_USER}@${BOX_IP}" 2>/dev/null || true

    # Establish master connection (runs in background)
    print_info "Establishing persistent SSH connection..."
    if ssh $SSH_OPTS -fN "${BOX_USER}@${BOX_IP}"; then
        print_success "SSH connection established (multiplexed)"
    else
        print_warning "Could not establish multiplexed SSH — will use individual connections"
    fi

    # Clean up master connection on exit (success or failure). This trap
    # REPLACES the cleanup_run trap registered with SSH_ERR_FILE above -- bash
    # keeps one handler per signal -- so it has to do that job too, or every
    # run on a box needing its own ControlMaster leaks the capture file.
    cleanup_ssh() {
        local rc=$?
        ssh -O exit -o ControlPath="${CONTROL_PATH}" "${BOX_USER}@${BOX_IP}" 2>/dev/null || true
        cleanup_run "$rc"
    }
    trap cleanup_ssh EXIT
else
    # Warm up the existing multiplexed connection
    print_info "Warming up SSH connection..."
    ssh $SSH_OPTS -o BatchMode=yes "${BOX_USER}@${BOX_IP}" "true" 2>/dev/null || true
    print_success "SSH connection ready (using existing multiplexing)"
fi

# =============================================================================
# STEP 2: Sudo Configuration
#
# MUST run here, right after SSH key setup and before the git/docker/DNS/
# firewall steps below: each of those uses `sudo`, so on a box whose login user
# lacks broad passwordless sudo they would each prompt for the sudo password (the
# extra prompts on a fresh install). Writing this NOPASSWD sudoers file first
# means one sudo prompt here, and every privileged step afterward is passwordless.
#
# THESE GRANTS MAKE ${BOX_USER} ROOT-EQUIVALENT, BY DESIGN. The list below is
# long and specific, which makes it look confined. It is not, and it cannot be
# made so by narrowing entries, because provisioning a box requires root:
#
#   - deploying udev rules is root by construction. The cp+reload pair below
#     is the whole point of this file, and udev runs commands as root via
#     RUN+=, so anyone who can write a rules file and reload it has root.
#   - the firewall grants install a script from world-writable /tmp to a
#     root-owned path and then run it. The root-owned destination stops a
#     LATER edit by another user; it does not stop the login user from
#     putting arbitrary content there in the first place.
#   - the box-config file (see _host_ops.boxcfg_sudoers_rules) grants
#     apt-get, which runs arbitrary commands as root through its own config.
#
# So: treat anyone holding the ${BOX_USER} SSH key as holding root on this
# box. Scoping individual entries here is blast-radius hygiene and an aid to
# reading the file -- worth doing, but do not describe it as containment.
# Real containment means replacing the three paths above with fixed
# root-owned wrapper scripts the login user cannot edit.
# =============================================================================
print_step "Configuring Passwordless Sudo"

# ONE sudo session, and only when the box needs one.
#
# Everything on a box that needs the sudo password is done in the single
# session below: both Lager sudoers files, the root-owned /etc/lager helper, and
# the packages a fresh box can be missing. A box that already has all of it
# is detected first, without a terminal, and the session is skipped -- so a
# reinstall asks for no password at all.
#
# This step used to run unconditionally ("it might have outdated rules"), which
# cost a password prompt on every install. The digest below is what makes
# skipping safe: it changes whenever the rules would.

# --- BEGIN sudo session render (extracted verbatim by test/unit/box/test_sudoers_contract.py) ---
# The box-config grants, handed over by `lager install`. _host_ops.py is their
# one source, and this script cannot import it, so install.py renders them and
# passes them in the environment. Run by hand, with neither variable set, this
# script writes lagerdata-udev alone, as it always has.
BOXCFG_SUDOERS_CONTENT="${LAGER_BOXCFG_SUDOERS_CONTENT:-}"
BOXCFG_SUDOERS_MARKER="${LAGER_BOXCFG_SUDOERS_MARKER:-}"
HAVE_BOXCFG=0
if [ -n "$BOXCFG_SUDOERS_CONTENT" ]; then
    # This text is about to be installed as a root-owned sudoers file, so it is
    # held to the one shape it is allowed to have: comments, blank lines, and
    # rules for THIS user running as root.
    # index() == 1 is "starts with", as a plain string: a user name is not a
    # regular expression, and the rule text holds parentheses.
    BOXCFG_BAD_LINES=$(printf '%s\n' "$BOXCFG_SUDOERS_CONTENT" \
        | awk -v want="${BOX_USER} ALL=(root) NOPASSWD: " \
            '!/^[[:space:]]*$/ && !/^#/ && index($0, want) != 1' || true)
    if [ -n "$BOXCFG_BAD_LINES" ]; then
        print_warning "Ignoring the box-config sudo rules handed to this script: a line is not a rule for ${BOX_USER}"
    elif ! printf '%s' "$BOXCFG_SUDOERS_MARKER" | grep -Eq '^/etc/lager/\.[A-Za-z0-9._-]+$'; then
        print_warning "Ignoring the box-config sudo rules handed to this script: the marker path is not under /etc/lager"
    else
        HAVE_BOXCFG=1
    fi
fi
if [ "$HAVE_BOXCFG" != "1" ]; then
    BOXCFG_SUDOERS_CONTENT=""
    BOXCFG_SUDOERS_MARKER=""
fi

# The host packages Lager needs (BlueZ), and the units they bring, handed over
# by `lager install` from _host_ops.HOST_APT_PACKAGES for the same reason as
# the rules above. Both end up in commands run as root, so each is held to a
# space-separated list of plain names; anything else is dropped. Run by hand,
# with neither set, the session installs neither.
HOST_APT_PACKAGES="${LAGER_HOST_APT_PACKAGES:-}"
HOST_SERVICES="${LAGER_HOST_SERVICES:-}"
HOST_PKG_LIST_RE='^([a-z0-9][a-z0-9.+-]*( [a-z0-9][a-z0-9.+-]*)*)?$'
# Each name starts with a letter or digit, so none can be read as an option.
HOST_UNIT_LIST_RE='^([A-Za-z0-9][A-Za-z0-9_.@-]*( [A-Za-z0-9][A-Za-z0-9_.@-]*)*)?$'
if [[ ! "$HOST_APT_PACKAGES" =~ $HOST_PKG_LIST_RE ]]; then
    print_warning "Ignoring the host package list handed to this script: not a list of package names"
    HOST_APT_PACKAGES=""
fi
if [[ ! "$HOST_SERVICES" =~ $HOST_UNIT_LIST_RE ]]; then
    print_warning "Ignoring the host service list handed to this script: not a list of unit names"
    HOST_SERVICES=""
fi
# `systemctl enable --now <unit>` for each, granted so `lager update` can
# re-enable a unit without a password. Rendered into the udev file below.
HOST_SERVICE_SUDOERS_RULES=""
for HOST_UNIT in $HOST_SERVICES; do
    HOST_SERVICE_SUDOERS_RULES="${HOST_SERVICE_SUDOERS_RULES}${BOX_USER} ALL=(ALL) NOPASSWD: /bin/systemctl enable --now ${HOST_UNIT}
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl enable --now ${HOST_UNIT}
"
done

ETC_LAGER_PERMS_SRC="${SCRIPT_DIR}/../security/etc_lager_perms.sh"
if [ ! -f "$ETC_LAGER_PERMS_SRC" ]; then
    print_error "Missing ${ETC_LAGER_PERMS_SRC} - this CLI install is incomplete"
    exit 1
fi

# --- BEGIN deploy sudoers digest (extracted verbatim by test/unit/box/test_sudoers_contract.py) ---
# The marker records a digest of everything the sudo session installs. The
# session is skipped only while the box's marker equals the digest of what THIS
# run would install, so each of these costs exactly one prompt and no more:
# a different --user, a different --corporate-vpn interface, a changed grant, a
# changed helper, changed box-config rules. Nobody has to remember to bump a
# version. Comment lines are left out, so rewording one does not charge every
# box a password.
#
# The name is versioned for the day the FORMAT of this file changes. The rules
# changing is what the digest is for.
DEPLOY_SUDOERS_MARKER="/etc/lager/.deploy-sudoers-v1"
ETC_LAGER_PERMS_HELPER="/usr/local/lib/lager/etc_lager_perms.sh"

lager_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum | cut -d' ' -f1
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 | cut -d' ' -f1
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 | sed 's/^.*= *//'
    else
        return 1
    fi
}

# $1: the rendered session script.  $2: the helper it installs.
deploy_sudoers_digest() {
    { grep -v '^[[:space:]]*#' "$1"; cat "$2"; } | lager_sha256
}
# --- END deploy sudoers digest ---

# The firewall grant, resolved here rather than left as a wildcard.
#
# sudo-rs rejects `*` in command arguments outright (#313), so the trailing
# wildcard this used to carry cannot stay. It does not need to: the ONLY
# invocation is the one in STEP 7 below, and its arguments are known right
# here -- either nothing, or `--corporate-vpn <iface>` from --corporate-vpn.
# The no-argument form is granted unconditionally a few lines down; this adds
# the exact argument form when, and only when, one was asked for.
FIREWALL_SUDOERS_RULES=""
if [ -n "$CORPORATE_VPN" ]; then
    FIREWALL_SUDOERS_RULES="${BOX_USER} ALL=(ALL) NOPASSWD: /usr/local/lib/lager/secure_box_firewall.sh --corporate-vpn ${CORPORATE_VPN}"
fi

# The PicoTech SDK goes in through the session unless --skip-picoscope.
PICOSCOPE_WANTED=1
if [ "${SKIP_PICOSCOPE:-false}" = true ]; then
    PICOSCOPE_WANTED=0
fi

# Create a temporary script on the box to set up sudoers
TEMP_SCRIPT=$(mktemp)
cat > "$TEMP_SCRIPT" << SCRIPT_EOF
#!/bin/bash
# \$1 is the digest this run computed; it is recorded at the very end.
DEPLOY_DIGEST="\${1:-}"
BOOT_DIR="\$(cd "\$(dirname "\$0")" && pwd)"

# The /etc/lager helper goes in FIRST, and only here. This is the one place
# its content can be set, and it needs the sudo password: no NOPASSWD grant
# installs it, so nothing can replace it later without that password. The
# grant written below names the installed path and nothing else.
if ! sudo install -D -m 0755 -o root -g root "\$BOOT_DIR/etc_lager_perms.sh" ${ETC_LAGER_PERMS_HELPER}; then
    echo "[ERROR] Could not install ${ETC_LAGER_PERMS_HELPER}"
    exit 1
fi

echo "Creating sudoers configuration for passwordless udev management..."

# Create sudoers file (using actual username: ${BOX_USER})
#
# The banner below is a byte-identical copy of _host_ops.UDEV_SUDOERS_BANNER
# (this script runs from shell and cannot import it); test_sudoers_contract.py
# pins the two together. It is what tells an operator who opens this file that
# Lager rewrites it wholesale -- a grant added here vanishes on the next
# install, and the incident that motivated the banner was exactly that.
# Staged to a temp file and validated BEFORE it is installed.
#
# This used to tee straight into /etc/sudoers.d/lagerdata-udev and run
# visudo -c afterwards, so a file that failed validation had already been
# installed -- the box was left with a BROKEN sudoers directory and the run
# aborted, which is worse than not having tried (#313). Validate first,
# install only on success.
LAGER_SUDOERS_TMP="\$(mktemp)"
cat > "\$LAGER_SUDOERS_TMP" << 'SUDOERS'
# Managed by lager install; manual edits are overwritten.
# Lager writes only the files it owns under /etc/sudoers.d/ and never touches
# any other file in this directory, so keep operator or platform grants in a
# SEPARATE file (for example /etc/sudoers.d/zz-local); those survive every
# Lager run.
#
# Purpose: let the ${BOX_USER} user deploy instrument USB permissions and the
# rest of the box provisioning below without a password prompt.
# Two staged rule files exist, both with fixed names: 99-instrument.rules
# (shipped in box/udev_rules/) and 99-lager-user.rules (written by
# lager box config apply -- see _host_ops.UDEV_RULES_FILENAME). Granting each
# by name rather than by glob is what makes this file valid under sudo-rs, and
# it is a narrower grant besides: /tmp/*.rules matched any attacker-staged
# file in a world-writable directory.
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/cp /tmp/99-instrument.rules /etc/udev/rules.d/
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/cp /tmp/99-lager-user.rules /etc/udev/rules.d/
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /etc/udev/rules.d/99-instrument.rules
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /etc/udev/rules.d/99-lager-user.rules
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/udevadm control --reload-rules
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/udevadm trigger
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/rm -f /tmp/99-instrument.rules
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/rm -f /tmp/99-lager-user.rules
# The instrument rules grant device access via GROUP="lager"; the deploy
# step below creates the group if missing (non-tty ssh, so it needs NOPASSWD).
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/sbin/groupadd lager
${BOX_USER} ALL=(ALL) NOPASSWD: /sbin/groupadd lager
# Modprobe blacklist deployment (0.20.0+: usbtmc blacklist for USB-TMC drivers)
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/cp /tmp/blacklist-usbtmc.conf /etc/modprobe.d/
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /etc/modprobe.d/blacklist-usbtmc.conf
${BOX_USER} ALL=(ALL) NOPASSWD: /sbin/modprobe -r usbtmc
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/rm -f /tmp/blacklist-usbtmc.conf
# PicoScope 7 apt repo: keyring + sources.list staged in /tmp then copied,
# matching the udev-rule pattern. apt-get itself is granted by
# /etc/sudoers.d/lager-box-config (NOPASSWD SETENV).
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/cp /tmp/picotech-archive-keyring.gpg /usr/share/keyrings/picotech-archive-keyring.gpg
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /usr/share/keyrings/picotech-archive-keyring.gpg
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/cp /tmp/picoscope7.list /etc/apt/sources.list.d/picoscope7.list
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /etc/apt/sources.list.d/picoscope7.list
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/rm -f /tmp/picotech-archive-keyring.gpg
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/rm -f /tmp/picoscope7.list
# Allow ${BOX_USER} user to manage /etc/lager directory permissions.
#
# Enumerated rather than wildcarded, because sudo-rs rejects a * in command
# arguments (#313). Note the escaped colons: ':' separates Cmnd_Spec entries in
# sudoers, so an unescaped one inside a command ARGUMENT is a syntax error and
# visudo refuses the whole file. The wildcard rules these replace never carried
# a colon, so nothing here needed escaping before. The list below is every mode and owner the tree actually
# applies through a grant, and it is SHORTER than the wildcard version was:
# the chown -R call sites (this script's own /etc/lager setup, and
# convert_to_sparse_checkout.sh) pass three arguments, which never matched a
# two-argument "chown * /etc/lager" rule in the first place. Those grants were
# already dead and are not resurrected here. chown on /etc/lager/version has
# no call site at all and is likewise dropped.
#
# The one genuinely dynamic value -- the login user's gid, for
# "chown 33:<gid> /etc/lager" in update.py -- is appended below, after this
# heredoc, because it can only be resolved on the box.
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 2775 /etc/lager
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 755 /etc/lager
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /etc/lager/saved_nets.json
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chown 33\:33 /etc/lager/saved_nets.json
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/chmod 2775 /etc/lager
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/chmod 755 /etc/lager
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/chmod 644 /etc/lager/saved_nets.json
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/chown 33\:33 /etc/lager/saved_nets.json
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/mkdir -p /etc/lager
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/tee /etc/lager/saved_nets.json
# /etc/lager/version and /etc/lager/ref need no sudo at all. Install and update
# both write them through one helper: a mktemp file inside /etc/lager, then an
# atomic rename over the target. The login user can do that because the
# deployment makes the directory group-writable and setgid, and replacing a file
# needs write access to its directory rather than to the file. The old
# rm + mv-from-/tmp + chmod grants for both files are therefore gone: nothing
# invoked them, and an unused NOPASSWD rule only widens what the login user can
# do as root.
# Allow ${BOX_USER} to write /etc/lager/bench.json (lager box dut edit/add-doc).
# /etc/lager is owned by www-data, so the login user can't create files there;
# the CLI stages to /tmp/lager-bench.json.tmp then cp's it in under this grant.
# Path-scoped (fixed source + dest), mirroring the tee/mv grants for
# saved_nets.json/version. Absolute /bin paths must match the CLI invocation
# byte-for-byte or sudo -n falls through to "a password is required".
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/cp /tmp/lager-bench.json.tmp /etc/lager/bench.json
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chmod 644 /etc/lager/bench.json
# Allow ${BOX_USER} user to enable Docker service for auto-start.
# Both path variants, for the reason stated in the block below: the grant has
# to match however the box's secure_path resolves systemctl. Only /bin was
# listed here, while restart and reset-failed list both -- so on a box that
# resolves /usr/bin/systemctl this grant missed, and the sudo systemctl enable
# docker call fell through to a password prompt, in a step that had no way to
# report one. (No backticks in this heredoc -- see the NOTE below.)
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/systemctl enable docker
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl enable docker
# --- Cover the deploy steps that run AFTER this block so they don't re-prompt
# for the sudo password. Absolute paths, with both /usr/sbin+/sbin and
# /bin+/usr/bin variants, so they match however the box's secure_path resolves
# each binary. ---
# Docker group membership (docker pre-flight):
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/sbin/usermod -aG docker ${BOX_USER}
${BOX_USER} ALL=(ALL) NOPASSWD: /sbin/usermod -aG docker ${BOX_USER}
# Docker container DNS (install daemon.json + restart docker):
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/install -m 0644 /tmp/lager_daemon.json /etc/docker/daemon.json
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/install -m 0644 /tmp/lager_daemon.json /etc/docker/daemon.json
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart docker
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart docker
# NOTE: no backticks anywhere in this heredoc -- its delimiter is unquoted
# (so \${BOX_USER} expands client-side), which means backticks would be run as
# command substitutions rather than written to the file.
#
# reset-failed before each restart. docker.service ships StartLimitBurst=3 /
# StartLimitInterval=60s, and one install legitimately starts it several times
# inside that window (package postinst, the pre-flight restart, the daemon.json
# restart). The fourth is refused and systemd latches the unit into
# "failed (start-limit-hit)", after which every further restart -- including
# this script's own retry -- fails instantly without attempting a start.
# reset-failed clears that counter, which is what makes the restarts below
# self-healing instead of permanently wedged.
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/systemctl reset-failed docker.service docker.socket
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl reset-failed docker.service docker.socket
# The other two commands of the Docker recovery chain. Both were run and
# neither was granted, so a box whose Docker needed restarting asked for the
# password again. Fixed commands with fixed arguments.
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/systemctl daemon-reload
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl daemon-reload
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart docker.socket
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart docker.socket
# /etc/lager ownership: the root-owned helper, by exact path. It replaces a
# sudo find and a recursive sudo chown, neither of which can ever be granted:
# find -exec runs anything as root, and a recursive chown cannot skip
# authorized_keys.d.
# The helper takes no arguments and refuses any it is given (exit 64), which is
# what makes a bare path safe here: sudoers lets a bare path run with any
# arguments, and the stricter spelling for "none" is not one every sudo
# implementation on a box is known to parse. A rule that fails to parse aborts
# the install (#313), so the refusal lives in the script, where it is tested.
# There is on purpose no grant that INSTALLS the helper -- unlike the firewall
# script below, it is put in place only inside the password session.
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/local/lib/lager/etc_lager_perms.sh
# Firewall: install the shipped script to a ROOT-owned path, then run it.
# The root-owned destination is what stops a LATER edit -- by another user, or
# by this one -- between install and execution; NOPASSWD directly on a /tmp
# path would leave that window wide open, since /tmp is world-writable.
# It does NOT confine the login user, who chooses the /tmp source content and
# so can install and run arbitrary code as root here. That is accepted: see
# the root-equivalence note in STEP 2 above.
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/install -D -m 0755 -o root -g root /tmp/secure_box_firewall.sh /usr/local/lib/lager/secure_box_firewall.sh
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/install -D -m 0755 -o root -g root /tmp/secure_box_firewall.sh /usr/local/lib/lager/secure_box_firewall.sh
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/local/lib/lager/secure_box_firewall.sh
${FIREWALL_SUDOERS_RULES}
${HOST_SERVICE_SUDOERS_RULES}
SUDOERS

# The gid-dependent grants. id -g can only be answered on the box, and the
# heredoc above is quoted so nothing in it expands here; this one is not.
# update.py runs: sudo /bin/chown 33:"$(id -g)" /etc/lager -- in its
# two-argument form, which is the shape a grant can actually match.
BOX_GID="\$(id -g)"
cat >> "\$LAGER_SUDOERS_TMP" << SUDOERS_DYNAMIC
${BOX_USER} ALL=(ALL) NOPASSWD: /bin/chown 33\:\${BOX_GID} /etc/lager
${BOX_USER} ALL=(ALL) NOPASSWD: /usr/bin/chown 33\:\${BOX_GID} /etc/lager
SUDOERS_DYNAMIC

# Validate the STAGED file, then install it. -f checks one file rather than
# the whole of /etc/sudoers.d, so a pre-existing unrelated problem cannot be
# blamed on this one -- and nothing broken ever reaches /etc/sudoers.d.
if sudo visudo -c -f "\$LAGER_SUDOERS_TMP"; then
    sudo install -m 0440 -o root -g root "\$LAGER_SUDOERS_TMP" /etc/sudoers.d/lagerdata-udev
    rm -f "\$LAGER_SUDOERS_TMP"
    echo "[OK] Sudoers configuration created successfully"
else
    echo "[ERROR] Invalid sudoers syntax -- /etc/sudoers.d/lagerdata-udev was NOT modified"
    if sudo --version 2>/dev/null | grep -qi 'sudo-rs'; then
        echo ""
        echo "This box is running sudo-rs, which rejects some constructs that"
        echo "classic sudo accepts (notably wildcards in command arguments)."
        echo "Lager writes a wildcard-free sudoers file, so if validation still"
        echo "failed here, please report the output above as a bug against"
        echo "lagerdata/lager -- it is not something you can fix by editing."
        echo ""
        echo "To unblock the install now, switch this box back to classic sudo"
        echo "(keep a second session with a working root shell open first):"
        echo "  sudo update-alternatives --set sudo /usr/bin/sudo.ws"
    fi
    rm -f "\$LAGER_SUDOERS_TMP"
    exit 1
fi

# /etc/lager, now that the helper is in and its grant is live. Runs here, in
# the session, so a fresh box needs no second prompt for it.
if ! sudo ${ETC_LAGER_PERMS_HELPER}; then
    echo "[ERROR] ${ETC_LAGER_PERMS_HELPER} failed -- /etc/lager is not set up"
    exit 1
fi
echo "[OK] /etc/lager is owned by uid 33 and writable by group \$(id -gn)"

# The box-config grants (/etc/sudoers.d/lager-box-config), in this same
# session. lager install used to write them in a session of its own at the end
# of the install, which was a second password prompt on every fresh box. Same
# discipline as the file above: stage, validate, and only then install. A
# failure here is not fatal -- lager install still has its own step for this
# file, and says what to do.
if [ "${HAVE_BOXCFG}" = "1" ]; then
    LAGER_BOXCFG_TMP="\$(mktemp)"
    cat > "\$LAGER_BOXCFG_TMP" << 'BOXCFG_RULES_EOF'
${BOXCFG_SUDOERS_CONTENT}
BOXCFG_RULES_EOF
    if sudo visudo -c -f "\$LAGER_BOXCFG_TMP"; then
        sudo install -m 0440 -o root -g root "\$LAGER_BOXCFG_TMP" /etc/sudoers.d/lager-box-config \\
            && sudo touch "${BOXCFG_SUDOERS_MARKER}" \\
            && sudo chmod 644 "${BOXCFG_SUDOERS_MARKER}" \\
            && echo "[OK] Passwordless sudo for lager box-config configured"
    else
        echo "[WARNING] The box-config sudo rules did not validate -- /etc/sudoers.d/lager-box-config was NOT modified"
    fi
    rm -f "\$LAGER_BOXCFG_TMP"
fi

# What a fresh box can be missing: Docker, its buildx plugin, python3-venv.
# Each is checked again later in the deploy, which stops with the manual steps
# if one is still missing. They used to be installed there, each in an ssh
# session of its own, and no Lager grant covers apt-get, usermod or the buildx
# download, so each one asked for the sudo password again (#597). Best effort
# here: a failure is reported, and the later check is what stops the install.
#
# sudo env VAR=value, not sudo VAR=value: sudo env_reset drops assignments made
# on its own command line unless the rule carries SETENV, and in a first
# install no Lager sudoers file exists yet, so these run under the operator's
# own sudo rights. sudo env runs /usr/bin/env as root and lets IT set the
# variables, so it does not depend on sudoers policy at all (#315). Never grant
# /usr/bin/env to make the other form work: that would grant everything.
lager_step() {
    lager_step_label=\$1; shift
    "\$@" && return 0
    lager_step_rc=\$?
    echo "[lager] STEP FAILED: \${lager_step_label} (exit \${lager_step_rc})" >&2
    return \$lager_step_rc
}

# Docker. ONE service start: docker.service declares Requires=docker.socket, so
# restarting the socket first bounced the service too, and with the package
# postinst's own start and the later DNS restart that hit StartLimitBurst and
# latched the unit into start-limit-hit. The socket restart stays only as the
# fallback for a box where Docker was removed once and the old socket unit
# lingers. Each link that can fail names itself, so a transcript that stops
# says where.
if ! command -v docker >/dev/null 2>&1; then
    echo "Installing Docker (this may take a few minutes)..."
    if lager_step 'apt-get update' sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get update \\
        && lager_step 'apt-get install -y docker.io docker-compose-v2' sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y docker.io docker-compose-v2 \\
        && lager_step 'systemctl daemon-reload' sudo systemctl daemon-reload \\
        && lager_step 'systemctl enable docker' sudo systemctl enable docker \\
        && { sudo systemctl reset-failed docker.service docker.socket 2>/dev/null || true; } \\
        && { sudo systemctl restart docker || {
                sudo systemctl reset-failed docker.service docker.socket 2>/dev/null || true
                sudo systemctl restart docker.socket 2>/dev/null || true
                lager_step 'systemctl restart docker' sudo systemctl restart docker
            }; } \\
        && lager_step 'usermod -aG docker ${BOX_USER}' sudo usermod -aG docker ${BOX_USER}; then
        echo "[OK] Docker installed"
    else
        echo "[ERROR] The Docker install did not complete. The step that failed is named above."
    fi
fi

# buildx: the box image is built with BuildKit, which needs it, and docker.io
# does not bundle it. The distro packages first.
if command -v docker >/dev/null 2>&1 && ! docker buildx version >/dev/null 2>&1; then
    echo "Installing the Docker buildx plugin..."
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get update -qq || true
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y docker-buildx \\
        || sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y docker-buildx-plugin \\
        || true
fi
# Then, if buildx still does not run, the official binary at the pinned
# version: downloaded as this user into the private staging directory, checked
# against its pinned sha256, and only then installed root-owned. It used to be
# fetched straight into place by a root curl, with nothing checked. An
# architecture with no pinned digest is refused, not given the amd64 binary.
lager_install_buildx_binary() {
    case "\$(uname -m)" in
        x86_64) buildx_arch=amd64; buildx_sha256=${BUILDX_SHA256_AMD64} ;;
        aarch64|arm64) buildx_arch=arm64; buildx_sha256=${BUILDX_SHA256_ARM64} ;;
        armv7l) buildx_arch=arm-v7; buildx_sha256=${BUILDX_SHA256_ARM_V7} ;;
        armv6l) buildx_arch=arm-v6; buildx_sha256=${BUILDX_SHA256_ARM_V6} ;;
        *) echo "[ERROR] No pinned buildx binary for \$(uname -m)"; return 1 ;;
    esac
    buildx_tmp="\$BOOT_DIR/docker-buildx"
    buildx_url="https://github.com/docker/buildx/releases/download/${BUILDX_VERSION}/buildx-${BUILDX_VERSION}.linux-\$buildx_arch"
    echo "Installing the official buildx ${BUILDX_VERSION} binary..."
    if ! { curl -fsSL "\$buildx_url" -o "\$buildx_tmp" || wget -qO "\$buildx_tmp" "\$buildx_url"; } 2>/dev/null; then
        echo "[ERROR] Could not download \$buildx_url"
        rm -f "\$buildx_tmp"
        return 1
    fi
    if ! printf '%s  %s\n' "\$buildx_sha256" "\$buildx_tmp" | sha256sum -c --status; then
        echo "[ERROR] The downloaded buildx binary does not match its pinned sha256. It was not installed."
        rm -f "\$buildx_tmp"
        return 1
    fi
    sudo install -D -m 0755 -o root -g root "\$buildx_tmp" /usr/local/lib/docker/cli-plugins/docker-buildx
    buildx_rc=\$?
    rm -f "\$buildx_tmp"
    return \$buildx_rc
}
if command -v docker >/dev/null 2>&1 && ! docker buildx version >/dev/null 2>&1; then
    lager_install_buildx_binary || true
fi
if command -v python3 >/dev/null 2>&1 && ! python3 -Im ensurepip --version >/dev/null 2>&1; then
    echo "Installing python3-venv..."
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get update -qq || true
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends python3-venv || true
fi

# The host packages Lager needs (BlueZ: Ubuntu Server ships without it, and BLE
# in the container uses the host's bluetoothd). Only what is missing, so a box
# that has them (Ubuntu Desktop) spends no time here. Best effort, like the two
# above: lager update installs anything still missing.
HOST_PKGS_MISSING=""
for pkg in ${HOST_APT_PACKAGES}; do
    dpkg-query -W -f='\${Status}' "\$pkg" 2>/dev/null | grep -q 'install ok installed' \\
        || HOST_PKGS_MISSING="\$HOST_PKGS_MISSING \$pkg"
done
if [ -n "\$HOST_PKGS_MISSING" ]; then
    echo "Installing\$HOST_PKGS_MISSING..."
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get update -qq || true
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends \$HOST_PKGS_MISSING || true
fi
# A host with no Bluetooth adapter is fine: bluetooth.service is conditioned on
# /sys/class/bluetooth, so this enables it and the start is skipped quietly.
for unit in ${HOST_SERVICES}; do
    sudo systemctl enable --now "\$unit" >/dev/null 2>&1 || true
done

# The PicoTech SDK, unless --skip-picoscope. Moved here from STEP 4.5 for the
# same reason as Docker: apt-get is not granted, so that step asked for the
# password again on every box without the SDK. Checked by its headers, as
# STEP 4.5 checks it afterwards. Best effort: a box without the SDK still
# comes up, without the oscilloscope daemon.
if [ "${PICOSCOPE_WANTED}" = "1" ] && ! sh -c '${PICOSCOPE_HEADERS_CHECK}'; then
    echo "Installing the PicoTech SDK: ${PICOSCOPE_PACKAGES}"
    echo "Libraries land in /opt/picoscope/lib and headers in /opt/picoscope/include."
    echo "PicoTech license: https://www.picotech.com/about/legal"
    if sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends gnupg wget ca-certificates \\
        && wget -O- https://labs.picotech.com/Release.gpg.key | gpg --dearmor > /tmp/picotech-archive-keyring.gpg \\
        && sudo /bin/cp /tmp/picotech-archive-keyring.gpg /usr/share/keyrings/picotech-archive-keyring.gpg \\
        && sudo /bin/chmod 644 /usr/share/keyrings/picotech-archive-keyring.gpg \\
        && sudo /bin/rm -f /tmp/picotech-archive-keyring.gpg \\
        && printf '%s\n' 'deb [signed-by=/usr/share/keyrings/picotech-archive-keyring.gpg] https://labs.picotech.com/picoscope7/debian/ picoscope main' > /tmp/picoscope7.list \\
        && sudo /bin/cp /tmp/picoscope7.list /etc/apt/sources.list.d/picoscope7.list \\
        && sudo /bin/chmod 644 /etc/apt/sources.list.d/picoscope7.list \\
        && sudo /bin/rm -f /tmp/picoscope7.list \\
        && sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get update \\
        && sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends ${PICOSCOPE_PACKAGES}; then
        echo "[OK] PicoTech packages installed"
    else
        echo "[WARNING] The PicoTech SDK install did not complete. The box comes up without the oscilloscope daemon."
    fi
fi

# LAST, and only after everything above: the marker says "this box has what
# digest X installs". Written without sudo -- /etc/lager is group-writable by
# this user as of the helper run above -- and moved into place so a reader
# never sees half a digest.
if [ -n "\$DEPLOY_DIGEST" ]; then
    printf '%s\n' "\$DEPLOY_DIGEST" > "${DEPLOY_SUDOERS_MARKER}.tmp" \\
        && mv -f "${DEPLOY_SUDOERS_MARKER}.tmp" "${DEPLOY_SUDOERS_MARKER}" \\
        || echo "[WARNING] Could not record ${DEPLOY_SUDOERS_MARKER}; the next install will ask for the password again"
fi
SCRIPT_EOF
# --- END sudo session render ---

# What this run would install, as one digest. Empty when this machine has no
# sha256 tool, and an empty digest never skips.
DEPLOY_DIGEST="$(deploy_sudoers_digest "$TEMP_SCRIPT" "$ETC_LAGER_PERMS_SRC" 2>/dev/null || true)"

# --- BEGIN deploy sudoers probe (extracted verbatim by test/unit/box/test_sudoers_contract.py) ---
# Is the session needed? Asked with no terminal, so nothing here can prompt:
# a sudo that wants a password fails, and that failure is the answer.
#
#   - the marker holds this run's digest: the rules on the box are these rules;
#   - the helper runs under sudo -n: the grant is really live, not just written
#     (this is also the /etc/lager repair every install performs);
#   - Docker and its buildx plugin are there, ensurepip is there or the box
#     has no python3 for it to belong to, every host package is installed, and
#     the PicoTech headers are there unless --skip-picoscope: nothing the
#     session would install is missing;
#   - the box-config marker is there and apt-get runs under sudo -n: lager
#     install's own check, a few minutes from now, will pass too.
#
# Deliberately no `sudo -l`: it is answered differently by different sudo
# implementations, and what matters is that the command runs.
DEPLOY_PROBE="test -n '${DEPLOY_DIGEST}'"
DEPLOY_PROBE="${DEPLOY_PROBE} && test \"\$(cat ${DEPLOY_SUDOERS_MARKER} 2>/dev/null)\" = '${DEPLOY_DIGEST}'"
DEPLOY_PROBE="${DEPLOY_PROBE} && sudo -n ${ETC_LAGER_PERMS_HELPER}"
DEPLOY_PROBE="${DEPLOY_PROBE} && command -v docker >/dev/null 2>&1 && docker buildx version >/dev/null 2>&1"
DEPLOY_PROBE="${DEPLOY_PROBE} && { ! command -v python3 >/dev/null 2>&1 || python3 -Im ensurepip --version >/dev/null 2>&1; }"
for pkg in $HOST_APT_PACKAGES; do
    DEPLOY_PROBE="${DEPLOY_PROBE} && dpkg-query -W -f='\${Status}' ${pkg} 2>/dev/null | grep -q 'install ok installed'"
done
if [ "$PICOSCOPE_WANTED" = "1" ]; then
    DEPLOY_PROBE="${DEPLOY_PROBE} && ( ${PICOSCOPE_HEADERS_CHECK} )"
fi
if [ "$HAVE_BOXCFG" = "1" ]; then
    DEPLOY_PROBE="${DEPLOY_PROBE} && test -f ${BOXCFG_SUDOERS_MARKER} && sudo -n /usr/bin/apt-get --version >/dev/null 2>&1"
fi

deploy_sudoers_current() {
    ssh $SSH_OPTS -o BatchMode=yes "${BOX_USER}@${BOX_IP}" "$DEPLOY_PROBE" >/dev/null 2>&1
}
# --- END deploy sudoers probe ---

# --- BEGIN deploy sudo terminal check (extracted verbatim by test/unit/box/test_sudoers_contract.py) ---
# The session reads the box's sudo password through `ssh -t`, and ssh opens a
# terminal on the box only when this side has one. Without it, sudo fails
# inside the session script, and the first error line names a file it could
# not install rather than the missing terminal. A login user whose sudo needs
# no password runs the session fine with no terminal, so only a sudo that
# would prompt stops the install here.
#
# `sudo -n -v`, not `sudo -n true`: a sudoers line granting NOPASSWD for
# /usr/bin/true alone passes the second while every command the session runs
# still asks. Under the default `verifypw=all`, -v passes only when every
# entry for the user is NOPASSWD (#690).
box_sudo_needs_password() {
    ! ssh $SSH_OPTS -o BatchMode=yes "${BOX_USER}@${BOX_IP}" "sudo -n -v" >/dev/null 2>&1
}

sudo_session_needs_a_terminal() {
    [ ! -t 0 ] && box_sudo_needs_password
}
# --- END deploy sudo terminal check ---

if deploy_sudoers_current; then
    print_success "Passwordless sudo is already configured and current - no password needed"
else
    if sudo_session_needs_a_terminal; then
        print_error "lager install needs an interactive terminal to ask for the box's sudo password once. Run it in a terminal."
        rm -f "$TEMP_SCRIPT"
        exit 1
    fi
    print_info "Setting up passwordless sudo (you will be asked for the sudo password once)..."
    echo ""

    # A private directory, not fixed names in /tmp. The helper staged here is
    # about to be installed root-owned and granted NOPASSWD, and /tmp is
    # world-writable: a fixed name is one another local user could be holding.
    BOOT_DIR="$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" 'mktemp -d /tmp/lager-bootstrap.XXXXXX' 2>/dev/null | tr -d '\r\n' || true)"
    if ! printf '%s' "$BOOT_DIR" | grep -Eq '^/tmp/lager-bootstrap\.[A-Za-z0-9]+$'; then
        print_error "Could not create a staging directory on the box"
        rm -f "$TEMP_SCRIPT"
        exit 1
    fi
    scp $SCP_OPTS "$TEMP_SCRIPT" "${BOX_USER}@${BOX_IP}:${BOOT_DIR}/setup_sudo.sh" >/dev/null
    scp $SCP_OPTS "$ETC_LAGER_PERMS_SRC" "${BOX_USER}@${BOX_IP}:${BOOT_DIR}/etc_lager_perms.sh" >/dev/null
    # -t for a terminal: this is the one step that may ask for a password.
    ssh_t "${BOX_USER}@${BOX_IP}" "bash ${BOOT_DIR}/setup_sudo.sh '${DEPLOY_DIGEST}'; rc=\$?; rm -rf ${BOOT_DIR}; exit \$rc"
    echo ""

    # Verify with the same question that would have skipped the step.
    if deploy_sudoers_current; then
        print_success "Sudo configuration completed"
    elif ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -f /etc/sudoers.d/lagerdata-udev" 2>/dev/null; then
        print_warning "Sudo is configured, but the box is missing something the next install will ask the password for again"
    else
        print_warning "Sudo setup may have failed - deployment may require password"
    fi
fi
rm -f "$TEMP_SCRIPT"

# Check for git on box (required for deployment)
print_info "Checking for git on box..."
if ssh $IDENTITY_OPT -o BatchMode=yes -o ConnectTimeout=10 "${BOX_USER}@${BOX_IP}" "command -v git &> /dev/null" 2>/dev/null; then
    print_success "git is installed on box"
else
    # Try with password auth
    if ssh $IDENTITY_OPT -o ConnectTimeout=10 "${BOX_USER}@${BOX_IP}" "command -v git &> /dev/null" 2>/dev/null; then
        print_success "git is installed on box"
    else
        print_error "git is not installed on box"
        echo ""
        echo "Please install git on the box first:"
        echo "  ssh ${BOX_USER}@${BOX_IP}"
        echo "  sudo apt update && sudo apt install -y git"
        exit 1
    fi
fi

# Check for Docker on box (required for running containers). The sudo session
# above installs it when it is missing; this only checks, so a box still
# without it stops here with the manual steps instead of asking for the sudo
# password a second time (#597).
print_info "Checking for Docker on box..."
if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "command -v docker >/dev/null 2>&1"; then
    print_success "Docker is installed on box"
else
    print_error "Docker is not installed on box"
    echo ""
    echo "The sudo session above installs it. If its output has a"
    echo "'[lager] STEP FAILED: <command>' line, that names the command that failed,"
    echo "with its own error output on the lines just before it."
    echo ""
    # These commands must stay equivalent to the session's Docker install. They
    # once were not: without `systemctl enable docker`, a box recovered by hand
    # kept working until its next reboot and then came up with no daemon.
    echo "Please install Docker manually on the box:"
    echo "  ssh ${BOX_USER}@${BOX_IP}"
    echo "  sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2"
    echo "  sudo systemctl daemon-reload"
    echo "  sudo systemctl enable docker && sudo systemctl restart docker"
    echo "  sudo usermod -aG docker ${BOX_USER}"
    echo "  # Log out and back in, then re-run this script"
    exit 1
fi

# Always ensure current user is in docker group (handles multi-user scenario).
# ${BOX_USER} expands client-side (not remote $USER, which non-interactive
# sessions may not export) and matches the NOPASSWD usermod grant exactly.
print_info "Ensuring ${BOX_USER} is in the docker group..."
ssh_t "${BOX_USER}@${BOX_IP}" "sudo usermod -aG docker ${BOX_USER}" 2>/dev/null || true

# Verify docker access works for this user
if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker info >/dev/null 2>&1"; then
    print_success "${BOX_USER} has docker access"
else
    # `docker info` fails for two distinct reasons; fix each in turn.
    #
    # (1) The daemon isn't running — seen on boxes where a previous docker
    # install/remove left a stale docker.socket unit loaded in systemd, so
    # the service can't start until a daemon-reload.
    if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "systemctl is-active --quiet docker"; then
        print_info "Docker daemon is not running - starting it..."
        # Same shape as the install step above: reset-failed clears any
        # start-limit latch (a unit in that state refuses every restart
        # instantly), one restart, and the socket dance only as a fallback.
        ssh_t "${BOX_USER}@${BOX_IP}" "
            sudo systemctl daemon-reload && \
            { sudo systemctl reset-failed docker.service docker.socket 2>/dev/null || true; } && \
            { sudo systemctl restart docker || {
                sudo systemctl reset-failed docker.service docker.socket 2>/dev/null || true
                sudo systemctl restart docker.socket 2>/dev/null || true
                sudo systemctl restart docker
            }; }
        " || true
    fi
    # (2) A fresh `usermod -aG docker` only shows up in NEW SSH logins, and
    # this whole run multiplexes every command over one master connection
    # established BEFORE the group change (either the user's ControlMaster or
    # the one this script sets up). Without a reconnect, the container steps
    # below die with "permission denied ... /var/run/docker.sock" and the
    # operator has to re-run the whole install. Cycle the master so the rest
    # of the run authenticates fresh — the key was installed in step 1, so
    # this costs no extra password prompt. ControlMaster=auto (both paths)
    # re-establishes the master on the next ssh automatically.
    print_info "Restarting SSH connection so docker group membership takes effect..."
    ssh $SSH_OPTS -O exit "${BOX_USER}@${BOX_IP}" 2>/dev/null || true
    sleep 1
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker info >/dev/null 2>&1"; then
        print_success "${BOX_USER} has docker access (after recovery)"
    else
        print_error "Docker is installed but not usable by ${BOX_USER}"
        echo ""
        echo "Check on the box:"
        echo "  systemctl status docker      # daemon should be active"
        echo "  journalctl -xeu docker.service   # why it did not start, if it is not"
        echo "  id -nG                       # should include 'docker'"
        echo "Then re-run this script."
        exit 1
    fi
fi

# Check the Docker buildx plugin. `lager update` builds the box image with
# BuildKit (box.Dockerfile uses a `# syntax=` directive and RUN --mount=type=cache
# cache mounts), which a plain `docker.io` install does NOT bundle on
# Ubuntu/Debian. Without buildx the build dies with "BuildKit is enabled but the
# buildx component is missing or broken". The sudo session above installs it,
# from the distro packages or as the pinned, checksummed official binary; this
# only checks, and stops with the manual steps.
print_info "Checking for the Docker buildx plugin on box..."
if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker buildx version >/dev/null 2>&1"; then
    print_success "Docker buildx plugin is installed on box"
else
    print_error "The Docker buildx plugin is missing or does not run"
    echo ""
    echo "The sudo session above installs it. Install it by hand on the box (x86-64),"
    echo "then re-run this script:"
    echo "  ssh ${BOX_USER}@${BOX_IP}"
    echo "  curl -fSL https://github.com/docker/buildx/releases/download/${BUILDX_VERSION}/buildx-${BUILDX_VERSION}.linux-amd64 -o /tmp/docker-buildx"
    echo "  echo '${BUILDX_SHA256_AMD64}  /tmp/docker-buildx' | sha256sum -c"
    echo "  sudo install -D -m 0755 /tmp/docker-buildx /usr/local/lib/docker/cli-plugins/docker-buildx"
    echo "  docker buildx version"
    exit 1
fi

# Configure Docker's container DNS. On boxes running systemd-resolved,
# /etc/resolv.conf only lists the 127.0.0.53 stub, which Docker can't use
# inside a container, so it silently falls back to 8.8.8.8. Where that public
# resolver is blocked or flaky, `docker build` can't resolve github.com/pypi
# and the image build dies on its git/pip clone steps. Point Docker at the
# box's real uplink resolvers (with public fallbacks) so builds resolve
# reliably. Requires a docker restart to take effect; configure_docker_dns.sh
# rolls the change back if Docker won't come up with it.
print_step "Configuring Docker DNS"
print_info "Pointing Docker's container DNS at the box's real uplink resolvers (you may be prompted for a password)..."
echo ""

scp $SCP_OPTS "${SCRIPT_DIR}/configure_docker_dns.sh" "${SCRIPT_DIR}/configure_docker_dns.py" "${BOX_USER}@${BOX_IP}:/tmp/" >/dev/null
if ssh_t "${BOX_USER}@${BOX_IP}" "chmod +x /tmp/configure_docker_dns.sh && /tmp/configure_docker_dns.sh; rc=\$?; rm -f /tmp/configure_docker_dns.sh /tmp/configure_docker_dns.py; exit \$rc"; then
    print_success "Docker DNS configured"
else
    print_warning "Could not configure Docker DNS - the box kept its previous Docker configuration"
    print_info "Docker is still running and the install will continue. If image builds later fail"
    print_info "with 'Could not resolve host', set \"dns\" in /etc/docker/daemon.json on the box."
fi
echo ""

# /etc/lager: exists, owned by the container user, writable by this user's
# group. One root-owned helper does all of it -- see
# cli/deployment/security/etc_lager_perms.sh for the ownership rules and for why
# authorized_keys.d is left alone.
#
# This ran as two steps, each in a terminal session of its own: a recursive
# `sudo chown` on a fresh box, and then, on EVERY install, a `sudo find ...
# -exec chown`. No sudoers rule granted either, so each one asked for the
# password -- and neither can be granted, since `find -exec` runs anything as
# root. The helper is granted by exact path instead.
#
# It has normally just run: inside the sudo session on a box that needed one,
# or as part of the check that skipped the session. It is run again here
# because this step must hold whatever happened above, and it is idempotent.
# No terminal first, so a box with the grant never sees a prompt; the fallback
# with a terminal is for a box where the grant did not take.
echo ""
print_info "Ensuring /etc/lager exists with the right ownership..."
if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "sudo -n ${ETC_LAGER_PERMS_HELPER}" 2>/dev/null; then
    print_success "/etc/lager is ready (www-data UID 33, group-writable by ${BOX_USER})"
elif ssh_t "${BOX_USER}@${BOX_IP}" "sudo ${ETC_LAGER_PERMS_HELPER}"; then
    print_success "/etc/lager is ready (www-data UID 33, group-writable by ${BOX_USER})"
else
    print_error "Could not set up /etc/lager on the box"
    echo ""
    echo "The sudo step above installs ${ETC_LAGER_PERMS_HELPER}."
    echo "Check that it completed, then run this script again."
    exit 1
fi

# Register the lager_box key in the box's key directory.
#
# MUST run after the chmod above, not back in STEP 1: /etc/lager does not
# exist (or is not group-writable) until this point, so an earlier attempt
# would fail on a fresh box for want of permission rather than for any real
# reason.
#
# Appending to authorized_keys — which STEP 1, `lager ssh-setup`, and
# `lager update` all do — INSTALLS the key but does not make it durable.
# start_box.sh rebuilds its managed block from this directory and preserves
# loose lines only against itself; another key manager that rebuilds
# authorized_keys from its own source drops every line outside its own
# markers, this key included, and start_box.sh then re-creates its block from
# the key directory alone. A key that was never registered here does not come
# back — and on a box that also sets PasswordAuthentication no, there is no
# route left to put it back.
#
# No sudo needed: /etc/lager is now 2775, group-owned by the login user.
# Non-fatal — the key works either way — but warned about, because the
# failure stays invisible until the day someone rebuilds that file.
if [ "$BOX_KEYS_MANAGED" != "1" ] && [ -f "$KEY_FILE.pub" ]; then
    KEY_REG_NAME="lager-box-$(id -un 2>/dev/null || echo user)-$(hostname -s 2>/dev/null || echo host)"
    # Plain filenames only, matching the CLI's own sanitising.
    KEY_REG_NAME=$(printf '%s' "$KEY_REG_NAME" | tr -c 'A-Za-z0-9._-' '-' | cut -c1-58)
    KEY_REG_PATH="/etc/lager/authorized_keys.d/${KEY_REG_NAME}.pub"
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
        "{ mkdir -p /etc/lager/authorized_keys.d 2>/dev/null || sudo -n mkdir -p /etc/lager/authorized_keys.d; } && { cat > '${KEY_REG_PATH}' 2>/dev/null || sudo -n tee '${KEY_REG_PATH}' >/dev/null; } && { chmod 644 '${KEY_REG_PATH}' 2>/dev/null || true; }" \
        < "$KEY_FILE.pub" >/dev/null 2>&1; then
        print_success "SSH key registered in /etc/lager/authorized_keys.d"
    else
        print_warning "Could not register the SSH key in /etc/lager/authorized_keys.d — it works now, but will not survive a rebuild of the box's authorized_keys"
    fi
fi

# Ensure saved_nets.json exists and is writable
if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -f /etc/lager/saved_nets.json" 2>/dev/null; then
    print_info "Initializing /etc/lager/saved_nets.json..."
    ssh_t "${BOX_USER}@${BOX_IP}" "echo '[]' | sudo tee /etc/lager/saved_nets.json > /dev/null && sudo chown 33:33 /etc/lager/saved_nets.json && sudo chmod 644 /etc/lager/saved_nets.json"
    print_success "saved_nets.json initialized (owned by www-data UID 33)"
else
    print_success "/etc/lager/saved_nets.json exists"
    # Ensure proper permissions for Docker container access (www-data UID 33)
    ssh_t "${BOX_USER}@${BOX_IP}" "sudo chown 33:33 /etc/lager/saved_nets.json && sudo chmod 644 /etc/lager/saved_nets.json"
fi

# =============================================================================
# STEP 2.5: Configure Firewall Security
# =============================================================================
print_step "Configuring Box Firewall"

if [ "$SKIP_FIREWALL" = true ]; then
    print_info "Skipping firewall configuration (--skip-firewall flag set)"
else
    print_info "Deploying firewall configuration script to box..."

    # Copy the firewall script to the box (located in ../security/)
    scp $SCP_OPTS "${SCRIPT_DIR}/../security/secure_box_firewall.sh" "${BOX_USER}@${BOX_IP}:/tmp/secure_box_firewall.sh" >/dev/null

    # Build firewall script arguments
    FIREWALL_ARGS=""
    if [ -n "$CORPORATE_VPN" ]; then
        FIREWALL_ARGS="--corporate-vpn $CORPORATE_VPN"
    fi

    print_info "Running firewall configuration on box..."
    echo ""

    # Install the script to a ROOT-owned path, then run it from there. The
    # passwordless-sudo file written earlier grants NOPASSWD only for this fixed
    # root-owned path (and the install into it), never a /tmp path — so the login
    # user can't swap the script out from under sudo. With the grant in place this
    # runs without a password prompt.
    ssh_t "${BOX_USER}@${BOX_IP}" "sudo /usr/bin/install -D -m 0755 -o root -g root /tmp/secure_box_firewall.sh /usr/local/lib/lager/secure_box_firewall.sh && sudo /usr/local/lib/lager/secure_box_firewall.sh $FIREWALL_ARGS && rm -f /tmp/secure_box_firewall.sh"

    echo ""
    print_success "Firewall configuration completed"
fi

# =============================================================================
# STEP 3: Deploy Box Code
# =============================================================================
print_step "Deploying Box Code"

    # ==========================================================================
    # Sparse Checkout Deployment via HTTPS (no authentication needed)
    # ==========================================================================
    print_info "Deploying via git sparse-checkout (version: ${GIT_VERSION})..."
    echo ""

    # Verify GitHub HTTPS connectivity (with timeout to prevent hangs)
    print_info "Checking GitHub connectivity..."
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "timeout 30 git ls-remote --exit-code https://github.com/lagerdata/lager.git HEAD" >/dev/null 2>&1; then
        print_success "GitHub is reachable via HTTPS"
    else
        # Re-run without suppression so SSH errors are visible
        print_error "Cannot reach GitHub from the box"
        ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "timeout 30 git ls-remote --exit-code https://github.com/lagerdata/lager.git HEAD" 2>&1 || true
        echo "The box needs internet access to clone from GitHub."
        echo "Check the box's network connectivity and DNS resolution."
        exit 1
    fi

    if [ -n "$FORK" ]; then
        print_info "Checking the fork ${FORK}..."
        if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "GIT_TERMINAL_PROMPT=0 timeout 30 git ls-remote --exit-code ${FORK_URL} HEAD" >/dev/null 2>&1; then
            print_error "Cannot read the fork ${FORK}"
            echo "The fork must exist and be public: the box fetches it anonymously over HTTPS."
            echo "Check it opens in a browser: https://github.com/${FORK}"
            exit 1
        fi
        if [ -n "$FORK_LS_REF" ] && ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "GIT_TERMINAL_PROMPT=0 timeout 30 git ls-remote --exit-code ${FORK_URL} ${FORK_LS_REF}" >/dev/null 2>&1; then
            print_error "'${GIT_VERSION}' not found on the fork ${FORK}"
            echo "Push it to the fork first, then check: https://github.com/${FORK}/tree/${GIT_VERSION}"
            exit 1
        fi
        print_success "Fork ${FORK} is readable"
    fi

    # Check if ~/box already exists and is a git repo
    HAS_GIT_REPO=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -d ~/box/.git && echo 'yes' || echo 'no'" 2>/dev/null) || {
        print_error "SSH connection failed while checking box state"
        echo "  The SSH connection to the box was lost."
        echo "  This may be due to network instability. Please try again."
        exit 1
    }

    # Also check if essential files exist (repo might be corrupted from previous flattening)
    HAS_START_SCRIPT=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -f ~/box/start_box.sh && echo 'yes' || echo 'no'" 2>/dev/null) || {
        print_error "SSH connection failed while checking box state"
        exit 1
    }
    HAS_BOX_SUBDIR=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -d ~/box/box && echo 'yes' || echo 'no'" 2>/dev/null) || {
        print_error "SSH connection failed while checking box state"
        exit 1
    }

    # If repo exists but is corrupted (no start_box.sh and no box/ subdir), force fresh clone
    if [ "$HAS_GIT_REPO" = "yes" ] && [ "$HAS_START_SCRIPT" = "no" ] && [ "$HAS_BOX_SUBDIR" = "no" ]; then
        print_warning "Existing repository is corrupted (missing essential files)"
        print_info "Removing corrupted repository and doing fresh clone..."
        ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "rm -rf ~/box" 2>/dev/null || true
        HAS_GIT_REPO="no"
    fi

    if [ "$HAS_GIT_REPO" = "yes" ]; then
        print_info "Existing git repository found - will update instead of re-clone"
        echo ""

        # Update existing sparse checkout (discard any local changes)
        # Re-configure sparse checkout to ensure box directory is included.
        # `git fetch origin --tags` is required so release tags are available.
        #
        # --force is load-bearing. A box cloned before a tag was re-created
        # upstream holds that tag at a different object, and an unforced fetch
        # exits non-zero on it ("would clobber existing tag"). This fetch is in
        # an && chain under `set -e`, so one stale tag aborted the whole deploy
        # -- permanently, because every later install failed the same way until
        # someone force-fetched by hand. Forcing is correct, not a workaround:
        # the next two commands are `git reset --hard` and `git clean -fd`, so
        # the script already asserts this checkout is a disposable mirror of
        # origin. A tag is no different.
        ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
            cd ~/box && \
            git sparse-checkout set box cli && \
            git fetch -q origin --tags --force && \
            ${FORK_FETCH_CMD}git reset --hard HEAD && \
            git clean -fd && \
            git checkout ${GIT_CHECKOUT} && \
            git reset --hard ${GIT_REF}
        "

        # After update, check if box/ subdirectory exists and flatten if needed.
        # Overwrite-safe: an older flat deploy can leave a non-empty top-level
        # dir (e.g. ~/box/lager with ignored *.pyc that `git clean -fd` keeps),
        # and a plain `mv box/* .` then dies with "cannot overwrite './lager':
        # Directory not empty". Remove each target first so the move always wins.
        if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -d ~/box/box" 2>/dev/null; then
            print_info "Flattening directory structure..."
            ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
                cd ~/box && \
                shopt -s dotglob && \
                for f in box/*; do rm -rf \"./\${f#box/}\" && mv \"\$f\" \"./\${f#box/}\" || exit 1; done && \
                rmdir box
            "
        fi

        print_success "Existing repository updated to ${GIT_VERSION}"
    else
        # Remove old box directory if exists (rsync-based or corrupted)
        print_info "Removing old box directory (if exists)..."
        ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "rm -rf ~/box" 2>/dev/null || true

        # Clone with sparse checkout
        print_info "Cloning repository with sparse checkout..."
        echo ""
        ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
            git clone --filter=blob:none --no-checkout https://github.com/lagerdata/lager.git ~/box && \
            cd ~/box && \
            git sparse-checkout init --cone && \
            git sparse-checkout set box cli && \
            ${FORK_FETCH_CMD}git checkout ${GIT_CHECKOUT}
        "

        # Check if box/ directory exists after checkout
        if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -d ~/box/box" 2>/dev/null; then
            print_error "The 'box/' directory does not exist at version '${GIT_VERSION}'"
            echo ""
            echo "This usually means the tag/branch doesn't have the expected directory structure."
            echo ""
            echo "Try running with a different version:"
            echo "  $0 ${BOX_IP} --version main"
            echo "  $0 ${BOX_IP} --version v0.15.0"
            echo ""
            exit 1
        fi

        # Flatten directory structure: move box/* to root. Overwrite-safe (see
        # the update path above): remove each target first so a pre-existing
        # non-empty top-level dir never aborts the move.
        print_info "Flattening directory structure..."
        ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
            cd ~/box && \
            shopt -s dotglob && \
            for f in box/*; do rm -rf \"./\${f#box/}\" && mv \"\$f\" \"./\${f#box/}\" || exit 1; done && \
            rmdir box
        "

        print_success "Repository cloned with sparse checkout"
    fi

    echo ""
    print_success "Box code deployed via sparse checkout (version: ${GIT_VERSION})"

# Deploy udev rules (from the box-side checkout).
#
# The rules ship in the repo's box/ directory, which the sparse checkout
# above just placed on the box (~/box/udev_rules after flattening) at
# exactly ${GIT_VERSION}. Deploying from that box-side copy works for every
# CLI install method: a pip-installed lager-cli ships only the cli/ package,
# so a host-side ../../../box path only exists for editable repo installs —
# with the old host-side scp, every pip-CLI install silently skipped udev
# deployment and fresh boxes came up with no instrument rules.
#
# This ssh session has no TTY for a sudo password prompt, so every sudo uses
# the exact absolute-path command granted NOPASSWD in
# /etc/sudoers.d/lagerdata-udev (written in step 2 above). One file per
# `sudo /bin/cp`: the grant pattern `/tmp/*.rules` matches exactly two
# arguments, so a multi-file glob expansion would fall outside the grant.
echo ""
print_info "Deploying udev rules from box checkout..."
if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
    if [ -d \$HOME/box/udev_rules ]; then SRC=\$HOME/box/udev_rules
    elif [ -d \$HOME/box/box/udev_rules ]; then SRC=\$HOME/box/box/udev_rules
    else
        echo '[ERROR] udev_rules directory not found in ~/box or ~/box/box'
        exit 1
    fi
    RULES_COUNT=\$(find \"\$SRC\" -maxdepth 1 -name '*.rules' 2>/dev/null | wc -l)
    if [ \"\$RULES_COUNT\" -eq 0 ]; then
        echo \"[ERROR] no .rules files found in \$SRC\"
        exit 1
    fi
    echo \"Installing \$RULES_COUNT udev rule(s) from \$SRC...\"
    getent group lager >/dev/null || sudo /usr/sbin/groupadd lager 2>/dev/null || sudo /sbin/groupadd lager || exit 1
    for f in \"\$SRC\"/*.rules; do
        b=\$(basename \"\$f\")
        cp \"\$f\" \"/tmp/\$b\" || exit 1
        sudo /bin/cp \"/tmp/\$b\" /etc/udev/rules.d/ || exit 1
        sudo /bin/chmod 644 \"/etc/udev/rules.d/\$b\" || exit 1
        rm -f \"/tmp/\$b\"
        echo \"  deployed \$b\"
    done
    sudo /usr/bin/udevadm control --reload-rules || exit 1
    sudo /usr/bin/udevadm trigger || exit 1
    echo '[OK] Udev rules deployed and activated'
"; then
    print_error "Udev rules deployment failed"
    echo ""
    echo "Without the udev rules, instruments are not accessible on this box."
    echo "The rules ship inside the box checkout (~/box/udev_rules); if you are"
    echo "installing a version that predates them, re-run with: --version main"
    exit 1
fi
print_success "Udev rules deployed successfully"

# Deploy modprobe.d blacklists (from the box-side checkout, same pattern and
# rationale as the udev rules above; 0.20.0+). This persistently keeps the
# Linux usbtmc kernel module from auto-binding to USB-TMC instruments, which
# would otherwise race pyvisa-py's libusb claim and produce [Errno 16]
# Resource busy. The install itself must succeed (hard error), but the
# usbtmc unload stays best-effort: `modprobe -r usbtmc` fails with EBUSY if
# anything has the device open — a reboot will clear it.
echo ""
print_info "Deploying modprobe.d blacklists from box checkout..."
if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
    if [ -d \$HOME/box/modprobe_d ]; then SRC=\$HOME/box/modprobe_d
    elif [ -d \$HOME/box/box/modprobe_d ]; then SRC=\$HOME/box/box/modprobe_d
    else
        echo '[ERROR] modprobe_d directory not found in ~/box or ~/box/box'
        exit 1
    fi
    CONF_COUNT=\$(find \"\$SRC\" -maxdepth 1 -name '*.conf' 2>/dev/null | wc -l)
    if [ \"\$CONF_COUNT\" -eq 0 ]; then
        echo \"[ERROR] no .conf files found in \$SRC\"
        exit 1
    fi
    echo \"Installing \$CONF_COUNT modprobe.d config(s) from \$SRC...\"
    for f in \"\$SRC\"/*.conf; do
        b=\$(basename \"\$f\")
        cp \"\$f\" \"/tmp/\$b\" || exit 1
        sudo /bin/cp \"/tmp/\$b\" /etc/modprobe.d/ || exit 1
        sudo /bin/chmod 644 \"/etc/modprobe.d/\$b\" || exit 1
        rm -f \"/tmp/\$b\"
        echo \"  deployed \$b\"
    done
    if lsmod | grep -q '^usbtmc'; then
        echo 'Attempting to unload usbtmc (will fail if a USB-TMC instrument is in use)...'
        if sudo /sbin/modprobe -r usbtmc 2>/dev/null; then
            echo '[OK] usbtmc unloaded; blacklist now in effect'
        else
            echo '[WARN] usbtmc still loaded with a device in use — reboot the box to clear'
        fi
    else
        echo '[OK] usbtmc not currently loaded'
    fi
"; then
    print_error "Modprobe.d blacklist deployment failed"
    echo ""
    echo "Without the usbtmc blacklist, USB-TMC instruments can hit"
    echo "'[Errno 16] Resource busy'. The configs ship inside the box checkout"
    echo "(~/box/modprobe_d); if you are installing a version that predates"
    echo "them, re-run with: --version main"
    exit 1
fi
print_success "Modprobe.d blacklists deployed successfully"


# =============================================================================
# Helper: Download and install J-Link using SEGGER's debian package
#
# When ``$1`` is empty, downloads SEGGER's floating "latest" .deb. When set,
# downloads that exact pinned version instead — useful for reproducing a
# specific build but not the everyday path.
# =============================================================================
download_jlink_on_box() {
    local jlink_version="$1"

    if [ -n "$jlink_version" ]; then
        print_info "Installing J-Link ${jlink_version} on box..."
    else
        print_info "Installing J-Link (latest) on box..."
    fi
    print_note "J-Link is proprietary software from SEGGER; installing it accepts SEGGER's terms: https://www.segger.com/products/debug-probes/j-link/tools/terms-of-use/"
    echo ""
    echo "By installing J-Link, you agree to SEGGER's license terms:"
    echo "  https://www.segger.com/products/debug-probes/j-link/tools/terms-of-use/"
    echo ""
    echo "Key points:"
    echo "  • Free to use with genuine SEGGER products"
    echo "  • May only be used with SEGGER J-Link hardware"
    echo "  • Not for use with counterfeit/clone products"
    echo ""

    # Install J-Link using the .deb package directly on box.
    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
        "BOX_USER=${BOX_USER} JLINK_VERSION=${jlink_version}" \
        bash << 'REMOTE_SCRIPT'
        set -e

        mkdir -p "/home/${BOX_USER}/third_party"
        cd /tmp

        # Versioned URL (when JLINK_VERSION is set) gives a reproducible
        # install; the unversioned URL tracks SEGGER's "latest" .deb. The
        # versioned path also picks the box's actual architecture so arm64
        # boxes can pin too — the unversioned floating URL only serves
        # x86_64, matching the historical default.
        if [ -n "${JLINK_VERSION}" ]; then
            BOX_ARCH=$(dpkg --print-architecture 2>/dev/null || uname -m)
            case "$BOX_ARCH" in
                amd64|x86_64)  SEGGER_ARCH="x86_64" ;;
                arm64|aarch64) SEGGER_ARCH="arm64" ;;
                armhf|armv7l)  SEGGER_ARCH="arm" ;;
                *)             SEGGER_ARCH="x86_64" ;;  # fall back to amd64
            esac
            DEB_URL="https://www.segger.com/downloads/jlink/JLink_Linux_${JLINK_VERSION}_${SEGGER_ARCH}.deb"
        else
            DEB_URL="https://www.segger.com/downloads/jlink/JLink_Linux_x86_64.deb"
        fi
        echo "Downloading: ${DEB_URL}"

        if command -v wget &> /dev/null; then
            wget --post-data="accept_license_agreement=accepted" -q --show-progress -O JLink.deb "$DEB_URL" 2>&1 || {
                echo "Download failed - trying alternative method..."
                wget -q --show-progress -O JLink.deb "$DEB_URL" 2>&1
            }
        elif command -v curl &> /dev/null; then
            curl -fL -d "accept_license_agreement=accepted" -# -o JLink.deb "$DEB_URL" 2>&1 || {
                echo "Download failed - trying alternative method..."
                curl -fL -# -o JLink.deb "$DEB_URL" 2>&1
            }
        else
            echo "Error: Neither wget nor curl is available"
            exit 1
        fi

        if [ ! -f JLink.deb ] || [ ! -s JLink.deb ]; then
            echo "Error: download failed - file is empty or missing."
            if [ -n "${JLINK_VERSION}" ]; then
                echo "Check that JLINK_VERSION='${JLINK_VERSION}' is a real SEGGER release."
            fi
            exit 1
        fi

        echo "Extracting J-Link from debian package..."

        # Use dpkg-deb if available (standard on Debian/Ubuntu), otherwise fall back to ar
        if command -v dpkg-deb &> /dev/null; then
            dpkg-deb -x JLink.deb extracted

            if [ -d extracted/opt/SEGGER ]; then
                # Find the J-Link directory (version may vary)
                JLINK_DIR=$(find extracted/opt/SEGGER -maxdepth 1 -type d -name "JLink*" | head -n 1)
                if [ -n "$JLINK_DIR" ]; then
                    mv "$JLINK_DIR" "/home/${BOX_USER}/third_party/"
                    echo "J-Link installed successfully to /home/${BOX_USER}/third_party/$(basename $JLINK_DIR)"
                    cd /tmp
                    rm -rf extracted JLink.deb
                    exit 0
                else
                    echo "Error: Could not find J-Link directory in package"
                    rm -rf extracted JLink.deb
                    exit 1
                fi
            else
                echo "Error: Package extraction failed - opt/SEGGER directory not found"
                rm -rf extracted JLink.deb
                exit 1
            fi
        elif command -v ar &> /dev/null; then
            # Fall back to ar if dpkg-deb is not available
            ar x JLink.deb

            # Debian packages can use either .tar.gz or .tar.xz compression
            # Extract only the opt/SEGGER directory to avoid permission errors
            if [ -f data.tar.xz ]; then
                tar xJf data.tar.xz ./opt/SEGGER 2>&1 | grep -v "Cannot utime\|Cannot change mode" || true
            elif [ -f data.tar.gz ]; then
                tar xzf data.tar.gz ./opt/SEGGER 2>&1 | grep -v "Cannot utime\|Cannot change mode" || true
            else
                echo "Error: Could not find data.tar.gz or data.tar.xz"
                exit 1
            fi

            # Move J-Link to third_party directory
            if [ -d opt/SEGGER ]; then
                # Find the J-Link directory (version may vary)
                JLINK_DIR=$(find opt/SEGGER -maxdepth 1 -type d -name "JLink*" | head -n 1)
                if [ -n "$JLINK_DIR" ]; then
                    mv "$JLINK_DIR" "/home/${BOX_USER}/third_party/"
                    echo "J-Link installed successfully to /home/${BOX_USER}/third_party/$(basename $JLINK_DIR)"
                else
                    echo "Error: Could not find J-Link directory in package"
                    exit 1
                fi
            else
                echo "Error: Package extraction failed - opt/SEGGER directory not found"
                exit 1
            fi

            # Cleanup
            cd /tmp
            rm -f JLink.deb control.tar.* data.tar.* debian-binary
            rm -rf opt etc usr var
        else
            echo "Error: Neither dpkg-deb nor ar is available for extracting .deb package"
            echo "Please install dpkg (standard) or binutils package"
            exit 1
        fi

REMOTE_SCRIPT

    return $?
}

# =============================================================================
# STEP 4: J-Link Installation (Optional)
# =============================================================================
print_step "Installing J-Link (Optional)"

if [ "$SKIP_JLINK" = true ]; then
    print_info "Skipping J-Link installation (--skip-jlink flag set)"
else
    # Check if J-Link is already on box (check for any version, not just hardcoded)
    print_info "Checking if J-Link is already installed on box..."

    # First check if any J-Link executable exists (any version)
    EXISTING_JLINK=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "find /home/${BOX_USER}/third_party -name JLinkGDBServerCLExe 2>/dev/null | head -n 1" || echo "")

    if [ -n "$EXISTING_JLINK" ]; then
        # J-Link already extracted and installed
        INSTALLED_DIR=$(dirname "$EXISTING_JLINK")
        print_success "J-Link already installed on box at: $(basename $INSTALLED_DIR)"
    else
        # Check if any J-Link tarball exists but needs extraction
        EXISTING_TGZ=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "find /home/${BOX_USER}/third_party -name 'JLink_Linux_*.tgz' 2>/dev/null | head -n 1" || echo "")

        if [ -n "$EXISTING_TGZ" ]; then
            # Found tarball - validate and extract it
            print_info "Found J-Link tarball on box: $(basename $EXISTING_TGZ)"
            print_info "Validating tarball..."

            # Validate the tarball is a valid gzip file
            if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "gzip -t $EXISTING_TGZ 2>/dev/null"; then
                print_info "Extracting J-Link..."
                ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "cd /home/${BOX_USER}/third_party && tar xzf $(basename $EXISTING_TGZ)"

                # Verify extraction
                EXTRACTED_JLINK=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "find /home/${BOX_USER}/third_party -name JLinkGDBServerCLExe 2>/dev/null | head -n 1" || echo "")
                if [ -n "$EXTRACTED_JLINK" ]; then
                    print_success "J-Link extracted successfully"
                else
                    print_warning "J-Link extraction may have failed - will download fresh"
                    # Remove corrupted tarball and download fresh
                    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "rm -f $EXISTING_TGZ"
                    EXISTING_TGZ=""  # Clear variable to trigger download
                fi
            else
                print_warning "Tarball is corrupted - removing and will download fresh"
                ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "rm -f $EXISTING_TGZ"
                EXISTING_TGZ=""  # Clear variable to trigger download
            fi
        fi

        # Download if no valid tarball exists
        if [ -z "$EXISTING_TGZ" ]; then
            # No J-Link found on box - download it automatically
            print_info "J-Link not found on this box - will download and install"
            echo ""

            # Download and install J-Link on the box using debian package.
            # ``$JLINK_VERSION`` is empty by default (floating "latest"); set
            # via ``--jlink-version`` to pin to a specific SEGGER release.
            if download_jlink_on_box "$JLINK_VERSION"; then
                # Verify installation
                INSTALLED_JLINK=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "find /home/${BOX_USER}/third_party -name JLinkGDBServerCLExe 2>/dev/null | head -n 1" || echo "")
                if [ -n "$INSTALLED_JLINK" ]; then
                    echo ""
                    print_success "J-Link installed successfully on box"
                else
                    print_warning "J-Link installation verification failed"
                    print_info "Debug will fall back to OpenOCD, which runs in the container"
                fi
            else
                print_warning "J-Link download failed"
                echo ""
                print_info "J-Link probes will not work until this is installed."
                print_info "OpenOCD ships in the container and drives ST-Link,"
                print_info "CMSIS-DAP and FTDI probes; those are unaffected."
                echo ""
            fi
        fi
    fi
fi

# =============================================================================
# STEP 4.5: PicoTech SDK (PicoScope drivers and headers)
# =============================================================================
# Each libps* package puts its family's library in /opt/picoscope/lib, which
# start_box.sh bind-mounts into the container for the daemon to dlopen, and
# its headers in /opt/picoscope/include/<family>/, which the daemon's build.rs
# generates bindings from. The headers are what decide whether a box gets a
# daemon at all, so they are what this step checks. The sudo session installs
# the packages (PICOSCOPE_PACKAGES, at the top of this script). Same packages
# and repo as .github/workflows/rust-checks.yml: the picoscope7 repo is the one
# PicoTech still publishes (the older /debian/ repo stopped in 2022 and has no
# arm64). libps6000a and libpsospa are there for the PicoConnectProbes.h the
# libps3000a headers include. A missing SDK is non-fatal: the box still comes up.
print_step "Checking the PicoTech SDK (Optional)"

if [ "$SKIP_PICOSCOPE" = true ]; then
    print_info "Skipping PicoScope SDK installation (--skip-picoscope flag set)"
else
    print_info "Checking for the PicoTech SDK headers on box..."
    # Headers rather than `dpkg-query picoscope`: a box with the libraries
    # but no headers still has no daemon, and has to be topped up.
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "$PICOSCOPE_HEADERS_CHECK"; then
        print_success "PicoTech SDK headers installed on box"
    else
        # The sudo session above installs the packages; this only checks, so a
        # failed install costs no second sudo password (#597).
        print_warning "No PicoScope family's headers are in /opt/picoscope/include on box"
        echo ""
        print_info "The box will still start, without the oscilloscope daemon."
        print_info "PicoScopes need the headers for their family, from:"
        print_info "  https://labs.picotech.com/picoscope7/debian/ picoscope main"
        print_info "  sudo apt-get install $PICOSCOPE_PACKAGES"
        echo ""
    fi
fi

# =============================================================================
# STEP 4.6: Install Lager CLI on Box Host
# =============================================================================
print_step "Installing Lager CLI on Box Host"

# Installs the CLI from the box's own checkout (~/box/cli, materialized by the
# sparse checkout above) into a dedicated venv at ~/.lager_venv, with the
# `lager` entry point symlinked into ~/.local/bin. The venv sidesteps PEP 668
# (externally-managed system Python on Ubuntu 23.04+/Debian 12+) and works on
# hosts with no pip3, and installing from the checkout keeps the host CLI
# version-matched to the deployed box code — so a self-hosted CI runner on the
# box can invoke `lager` locally. Non-fatal: the box works without it.
#
# Mirrors host_cli_install_cmd() in cli/commands/utility/_host_cli.py — keep
# the two in sync (test/unit/cli/test_host_cli.py pins the load-bearing literals).
HOST_CLI_STATUS="not installed"
HOST_CLI_VERSION=""

print_info "Checking host python3 version..."
HOST_PY_OK=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "python3 -c 'import sys; print(1 if sys.version_info >= (3, 10) else 0)'" 2>/dev/null || echo 0)
if [ "$HOST_PY_OK" != "1" ]; then
    print_warning "Host python3 is missing or older than 3.10 (the CLI's floor) - skipping host CLI install"
    HOST_CLI_STATUS="skipped (host python3 too old or missing)"
else
    # `python3 -m venv` needs a working ensurepip, which on Debian/Ubuntu
    # means the python3-venv package. Best-effort: the install below is what
    # decides, and reports honestly if this didn't take.
    # The sudo session above installs python3-venv; this only warns, so it
    # costs no second sudo password (#597).
    if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "python3 -Im ensurepip --version >/dev/null 2>&1"; then
        print_warning "python3-venv is missing on box (sudo apt-get install python3-venv)"
    fi

    print_info "Installing lager CLI into ~/.lager_venv on the box host..."
    # Exit-code based on purpose: pip's stdout is not parsed. Grepping pip
    # output through a pipe loses the real exit code, which is how the removed
    # pyOCD step managed to report "encountered issues" for a pip3 that was
    # never installed. The distinct codes match HOST_CLI_EXIT_MESSAGES in
    # _host_cli.py.
    set +e
    HOST_CLI_OUTPUT=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" '
        test -d "$HOME/box/cli" || git -C "$HOME/box" sparse-checkout add cli 2>/dev/null || exit 41
        "$HOME/.lager_venv/bin/python" -c "import pip" >/dev/null 2>&1 || { rm -rf "$HOME/.lager_venv" && python3 -m venv "$HOME/.lager_venv"; } || exit 42
        "$HOME/.lager_venv/bin/pip" install --quiet "$HOME/box/cli" || exit 43
        mkdir -p "$HOME/.local/bin" && ln -sfn "$HOME/.lager_venv/bin/lager" "$HOME/.local/bin/lager" || exit 44
        rm -f "$HOME/.local/bin/lager-mcp" || true
        if [ -d "$HOME/.lager" ]; then rm -rf "$HOME/.lager/venv"; rmdir "$HOME/.lager" 2>/dev/null || true; fi
        "$HOME/.lager_venv/bin/python" -c "import cli; print(cli.__version__)"
    ' 2>&1)
    HOST_CLI_RC=$?
    set -e

    if [ "$HOST_CLI_RC" -eq 0 ]; then
        HOST_CLI_VERSION=$(printf '%s\n' "$HOST_CLI_OUTPUT" | tail -n 1)
        HOST_CLI_STATUS="installed"
        print_success "Host CLI installed (version: ${HOST_CLI_VERSION}) -> ~/.local/bin/lager"
        print_info "Note: \$HOME/.local/bin may not be on PATH until the next login; the absolute path always works"
    else
        case "$HOST_CLI_RC" in
            41) HOST_CLI_REASON="could not materialize ~/box/cli (git sparse-checkout add failed — git too old, or fetch blocked?)" ;;
            42) HOST_CLI_REASON="venv creation failed (see the error above; on Debian/Ubuntu it is python3-venv that provides the ensurepip a venv needs)" ;;
            43) HOST_CLI_REASON="pip install of ~/box/cli failed" ;;
            44) HOST_CLI_REASON="could not symlink lager into ~/.local/bin" ;;
            *)  HOST_CLI_REASON="install command failed (exit ${HOST_CLI_RC})" ;;
        esac
        print_warning "Host CLI install failed: ${HOST_CLI_REASON}"
        HOST_CLI_STATUS="FAILED (${HOST_CLI_REASON})"
        echo ""
        echo "  The box works without it. You can install it manually later:"
        echo "    ssh ${BOX_USER}@${BOX_IP} 'python3 -m venv ~/.lager_venv && ~/.lager_venv/bin/pip install ~/box/cli'"
        echo ""
    fi
fi

# =============================================================================
# STEP 5: Start Docker Containers
# =============================================================================
print_step "Starting Docker Containers"

# This is the step that covers a box recovered by hand: the install block
# above is skipped entirely once `command -v docker` succeeds, so this is the
# only place a manually-installed docker gets enabled for boot.
#
# It is best-effort by design -- a box that cannot enable the unit still works
# until it reboots, and failing the whole deploy over it would be worse. But it
# used to discard the result and print "Docker service enabled" either way,
# which is the same defect as the install step: a claim the script never
# checked. Report what is actually true and let the deploy continue.
#
# Three outcomes, not two. `systemctl is-enabled` answers 0 for enabled and 1
# for disabled or masked; ssh answers 255 when it never reached the box at all.
# Folding 255 in with 1 would state a fact about the unit from an exit code
# that never got near it -- the same unchecked claim this step was fixed to
# stop making, just inverted.
print_info "Ensuring Docker service is enabled (for auto-start on boot)..."
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "sudo systemctl enable docker >/dev/null 2>&1" || true
ENABLE_STATE_RC=0
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "systemctl is-enabled --quiet docker" || ENABLE_STATE_RC=$?
if [ "$ENABLE_STATE_RC" -eq 0 ]; then
    print_success "Docker service enabled"
elif [ "$ENABLE_STATE_RC" -eq 255 ]; then
    print_warning "Could not reach the box to check whether Docker is enabled for auto-start"
else
    print_warning "Docker is NOT enabled for auto-start - the box will come up without a docker daemon after a reboot"
    echo "  Enable it by hand: ssh ${BOX_USER}@${BOX_IP} 'sudo systemctl enable docker'"
fi

# --- BEGIN image and container handoff ---
# Every docker command in this step is best-effort (`|| true`), so a daemon that is
# down leaves no trace in them and start_box.sh is the first thing to notice -- failing
# on `docker network create` with a bare "Cannot connect to the Docker daemon", well
# after whatever actually stopped it. Check explicitly, before anything below touches
# Docker, while the cause is still near. The image pre-pull below needs the daemon too.
print_info "Verifying the Docker daemon is running..."
if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker info >/dev/null 2>&1"; then
    print_error "The Docker daemon is not running on the box"
    echo ""
    # Ask the unit WHY before guessing. "start-limit-hit" and a bad daemon.json
    # are different failures with different fixes, and the daemon.json guess was
    # wrong in the one case we have actually seen: writing daemon.json is simply
    # the step before the restart that fails, so the hint fired on a healthy
    # config and sent debugging down the wrong path entirely.
    DOCKER_RESULT=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "systemctl show docker -p Result --value 2>/dev/null" 2>/dev/null || true)
    if [ "$DOCKER_RESULT" = "start-limit-hit" ]; then
        echo "  systemd refused to start it: too many starts in too short a window."
        echo "  docker.service ships StartLimitBurst=3 / StartLimitInterval=60s, and"
        echo "  the unit is now latched -- every further restart fails instantly"
        echo "  without attempting a start. The daemon itself is likely fine."
        echo ""
        echo "  On the box:"
        echo "    sudo systemctl reset-failed docker.service docker.socket"
        echo "    sudo systemctl start docker"
        echo ""
        echo "  Then re-run this script."
    else
        echo "  Nothing can be deployed until it starts. On the box:"
        echo "    sudo systemctl status docker"
        echo "    sudo journalctl -u docker -n 50 --no-pager"
        echo ""
        echo "  A daemon that refuses to start usually has a bad /etc/docker/daemon.json."
    fi
    echo ""
    exit 1
fi
print_success "Docker daemon is running"
echo ""

# The image this deploy replaces: its ID, and whether the publisher built it
# (it carries the version label) or this box did. Read before anything below
# moves the `lager` tag. The cleanup after the start removes exactly this
# image, and the build cache is cleared only when the box had been building.
REPLACED_IMAGE_INFO=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
    'docker image inspect --format "{{.Id}}|{{index .Config.Labels \"org.opencontainers.image.version\"}}" lager 2>/dev/null' \
    2>/dev/null || true)
REPLACED_IMAGE_ID=""
REPLACED_IMAGE_PUBLISHED=""
case "$REPLACED_IMAGE_INFO" in
    sha256:*)
        REPLACED_IMAGE_ID="${REPLACED_IMAGE_INFO%%|*}"
        case "${REPLACED_IMAGE_INFO#*|}" in
            ''|'<no value>') REPLACED_IMAGE_PUBLISHED=0 ;;
            *) REPLACED_IMAGE_PUBLISHED=1 ;;
        esac
        ;;
esac

# Remove lager's own dangling images while the old containers still run.
# lager's own dangling images, all of them: those carrying box.Dockerfile's
# `lager.box` label, and the ones built before the label existed, known by the
# command every lager image has started since the first one,
# /usr/local/bin/start-services.sh. Dangling only (never a named image), and
# no -f, so Docker refuses any image a container still uses. An image pulled
# by digest is dangling until it is tagged `lager`, so this never runs between
# a pull and its tag. Identical in update.py, start_box.sh and
# setup_and_deploy_box.sh (test_image_cleanup pins it).
LAGER_IMAGE_SWEEP='docker image prune -f --filter label=lager.box=1 >/dev/null 2>&1; for i in $(docker images -q --filter dangling=true 2>/dev/null); do case "$(docker image inspect --format "{{json .Config.Cmd}}" "$i" 2>/dev/null)" in *"/usr/local/bin/start-services.sh"*) docker rmi "$i" >/dev/null 2>&1;; esac; done; true'

# Limited to lager's own images (LAGER_IMAGE_SWEEP above): Docker is shared with whatever
# else runs on the box, and an unfiltered prune removed their dangling images
# too. Never -a: that would also delete images belonging to third-party
# containers stopped at this moment, which this script cannot re-pull.
#
# This runs BEFORE the pre-pull below, never after it. An image pulled by digest
# carries no tag until start_box.sh names it `lager`, so a prune that ran after
# the pull could reach the image this deploy just downloaded.
print_info "Removing dangling lager images..."
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "$LAGER_IMAGE_SWEEP" 2>/dev/null || true
print_success "Dangling lager images removed"
echo ""

# --- BEGIN image pre-pull ---
# Print the remote command that pulls the pre-built image onto the box by digest.
#
# start_box.sh pulls the same digest itself, but it runs after the containers
# below are gone, so on its own the box would sit down for the whole ~1 GB
# transfer. This pull runs first, while the box still serves. start_box.sh then
# finds every layer already present, and it still verifies the version label
# before it tags anything.
#
# The shape matches update.py's _docker_pull_cmd: a throwaway docker config so
# the request goes out anonymously, the box's own platform, a 300s ceiling, and
# the pull's exit status kept past the cleanup. $(dpkg ...) and $cfg stay
# literal here and expand on the box.
box_image_prepull_cmd() {
    local ref="$1"
    local platform='linux/$(dpkg --print-architecture 2>/dev/null || uname -m)'
    local pull="docker --config \"\$cfg\" pull --platform \"${platform}\" ${ref}"
    printf '%s' "cfg=\$(mktemp -d) || exit 1; "
    printf '%s' "if command -v timeout >/dev/null 2>&1; then timeout 300 ${pull}; else ${pull}; fi; "
    printf '%s\n' "rc=\$?; rm -rf \"\$cfg\"; exit \$rc"
}
# --- END image pre-pull ---

# Resolve the pre-built image, then pull it while the old containers still
# serve. On any miss -- unpublished tag, unreachable registry, no curl, a pull
# that fails -- LAGER_BOX_IMAGE_ENV stays empty and start_box.sh builds, exactly
# as it always has.
LAGER_BOX_IMAGE_ENV=""
BOX_IMAGE_PREPULLED=0
BOX_IMAGE_DIGEST_REF=""

# USB-202: the flag when given, otherwise the box's own marker, which
# start_box.sh writes and `lager update` reads. The published image is built
# without the library, so a box with it on builds; and the build below has to
# be told, or a reinstall would quietly drop the library from a box that uses
# it. Read before the pull, which it decides.
#
# A box with neither marker never chose. One that already uses a USB-202 (a
# saved net naming one, or an MCC device on USB) keeps the library, as every
# image before it was opt-in did; it is treated as --with-usb202, so
# start_box.sh records the marker. Same test as usb202_in_use in start_box.sh.
if [ -n "$WITH_USB202_ARG" ]; then
    USB202_ON="$WITH_USB202_ARG"
elif ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -f /etc/lager/with_usb202" 2>/dev/null; then
    USB202_ON=1
elif ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test ! -f /etc/lager/without_usb202 && { grep -qiE 'usb-?202' /etc/lager/saved_nets.json 2>/dev/null || grep -qx 09db /sys/bus/usb/devices/*/idVendor 2>/dev/null; }" 2>/dev/null; then
    print_warning "USB-202 in use on this box (a saved net or an MCC device): keeping its library, so the image builds on the box. Pass --without-usb202 to leave it out."
    USB202_ON=1
    WITH_USB202_ARG=1
else
    USB202_ON=0
fi
# Passed to start_box.sh only when given, so it records the choice; an older
# checkout's start_box.sh ignores flags it does not know.
START_BOX_USB202_FLAG=""
case "$WITH_USB202_ARG" in
    1) START_BOX_USB202_FLAG=" --with-usb202" ;;
    0) START_BOX_USB202_FLAG=" --without-usb202" ;;
esac

if [ "$BOX_IMAGE_PULL" != "0" ] && [ -n "$BOX_IMAGE_TAG_REF" ] && [ "$USB202_ON" = "1" ]; then
    print_info "USB-202 support is on for this box; the pre-built image leaves it out (building on the box)."
elif [ "$BOX_IMAGE_PULL" != "0" ] && [ -n "$BOX_IMAGE_TAG_REF" ]; then
    print_info "Resolving pre-built image ${BOX_IMAGE_TAG_REF}..."
    # The reason is captured rather than left to scroll past as bare stderr:
    # "not published" for a tag that should have one means the publish workflow
    # did not run, which is a thing someone has to go fix, and it is invisible
    # if it arrives unlabelled among a hundred other lines.
    RESOLVE_ERR=$(mktemp)
    BOX_IMAGE_RESOLVED=0
    if BOX_IMAGE_DIGEST=$(resolve_box_image_digest "$BOX_IMAGE_TAG_REF" 2>"$RESOLVE_ERR"); then
        BOX_IMAGE_RESOLVED=1
    elif ! grep -q "no content digest" "$RESOLVE_ERR"; then
        # This machine could not reach the registry; the box, which is what
        # pulls, often can (a network that inspects TLS, a proxy). Ask it,
        # with this same function, so there is one resolver. Not for an
        # unpublished tag: the box would get the same answer.
        print_info "This machine could not reach the registry ($(tr -d '\n' < "$RESOLVE_ERR")); asking the box"
        if BOX_IMAGE_DIGEST=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
                "$(declare -f resolve_box_image_digest); resolve_box_image_digest '${BOX_IMAGE_TAG_REF}'" \
                2>"$RESOLVE_ERR"); then
            BOX_IMAGE_RESOLVED=1
        fi
    fi
    if [ "$BOX_IMAGE_RESOLVED" = "1" ]; then
        print_success "Pre-built image resolved (${BOX_IMAGE_DIGEST:0:19}...)"
        # The digest becomes part of a remote command line, so hold it to the
        # one shape a registry digest has before it goes anywhere near ssh.
        if ! printf '%s' "$BOX_IMAGE_DIGEST" | grep -Eq '^sha256:[0-9a-f]{64}$'; then
            print_warning "The registry returned a digest in an unexpected form; building on the box instead"
        else
            BOX_IMAGE_DIGEST_REF="${BOX_IMAGE_REGISTRY}@${BOX_IMAGE_DIGEST}"
            print_info "Pulling the pre-built image while the current containers keep running..."
            PULL_ERR=$(mktemp)
            if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "$(box_image_prepull_cmd "$BOX_IMAGE_DIGEST_REF")" 2>"$PULL_ERR"; then
                LAGER_BOX_IMAGE_ENV="LAGER_BOX_IMAGE=${BOX_IMAGE_DIGEST_REF} LAGER_BOX_IMAGE_VERSION=${GIT_VERSION} "
                BOX_IMAGE_PREPULLED=1
                print_success "Pre-built image pulled"
            else
                print_warning "Pre-built image pull failed ($(grep -v '^[[:space:]]*$' "$PULL_ERR" | tail -n 1 | tr -d '\r')); building on the box instead"
            fi
            rm -f "$PULL_ERR"
        fi
    else
        print_warning "Pre-built image unavailable ($(tr -d '\n' < "$RESOLVE_ERR")); building on the box instead"
    fi
    rm -f "$RESOLVE_ERR"
elif [ "$BOX_IMAGE_PULL" != "0" ]; then
    # Only release tags are published, so a branch target has no image and
    # never will. Say so once, with the number, rather than silently spending
    # fifteen minutes on a build the operator could have skipped.
    print_info "No pre-built image for '${GIT_VERSION}' -- only release tags are published."
    print_info "A release tag (--version vX.Y.Z) pulls its image in a few minutes instead of building it."
fi
echo ""

# Port preflight, while the current containers still run. start_box.sh decides
# the publish mode (a gateway on lagernet that already holds lager's ports
# means --no-publish) and exits 5 if another container holds a port lager
# would publish. Run here, before the teardown below, a conflict leaves the
# box serving instead of with no lager container at all. An older checkout's
# start_box.sh ignores unknown flags and would run a full start, so ask only
# a script that knows the flag.
print_info "Checking host ports..."
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
    "cd ~/box && if grep -q -- '--preflight' start_box.sh; then chmod +x start_box.sh && ./start_box.sh --preflight; fi"

# Ahead of the build below: while it runs, the new image and the one the
# current container uses both sit on disk.
print_info "Checking available disk space..."
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "df -h / | tail -n 1 | awk '{print \"Available: \" \$4 \" (\" \$5 \" used)\"}'" 2>/dev/null || true
echo ""

# Build before the teardown, never after it. A build on the box takes about 15
# minutes cold, and start_box.sh used to run it with the old containers already
# removed, so the box answered nothing for the whole build. Building here keeps
# the current container serving on its own image until the new one exists;
# start_box.sh is then told to skip its build and only swap containers.
#
# A failed build exits before anything is stopped, leaving the box as it was.
#
# The build branch of start_box.sh also drops /etc/lager/image-source, a record
# of an earlier registry pull that no longer describes the image. Skipping that
# branch must not skip the cleanup, so it happens here.
#
# An older checkout's start_box.sh that does not know LAGER_SKIP_BUILD simply
# builds again, from the cache this build just warmed.
LAGER_SKIP_BUILD_ENV=""
if [ "$BOX_IMAGE_PREPULLED" != "1" ]; then
    print_info "Building Lager Box container while the current one keeps serving..."
    echo ""
    if ! ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
        "cd ~/box/lager && DOCKER_BUILDKIT=1 docker build -f docker/box.Dockerfile -t lager --build-arg LAGER_USB202=${USB202_ON} . && { rm -f /etc/lager/image-source 2>/dev/null || true; }"; then
        print_error "The box image failed to build"
        echo "  Nothing was stopped: the box is still running its previous containers."
        echo "  Fix the build error above, then re-run the install."
        exit 1
    fi
    print_success "Lager Box container built"
    LAGER_SKIP_BUILD_ENV="LAGER_SKIP_BUILD=1 "
    echo ""
fi

# Build a stale oscilloscope daemon now, while the current container still
# serves, rather than in start_box.sh after the teardown below. The script is
# the one start_box.sh sources, run on its own against the new image: the
# pulled digest, or the `lager` image the build above just made (the old
# container keeps running on its previous image). It does nothing when the
# daemon is current, and it is never fatal -- start_box.sh tries again. A
# checkout that predates the script skips this and builds as it always did.
if [ -n "$BOX_IMAGE_DIGEST_REF" ] && [ "$BOX_IMAGE_PREPULLED" = "1" ]; then
    DAEMON_IMAGE="$BOX_IMAGE_DIGEST_REF"
else
    DAEMON_IMAGE=lager
fi
# Exit 0 is current or built, 1 a failed build, 2 skipped (no daemon source
# or no image to build against), which is not worth a warning.
DAEMON_PREBUILD_RC=0
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
    "cd ~/box && if [ -f oscilloscope_daemon.sh ]; then LAGER_DAEMON_IMAGE=${DAEMON_IMAGE} bash ./oscilloscope_daemon.sh; fi" \
    || DAEMON_PREBUILD_RC=$?
if [ "$DAEMON_PREBUILD_RC" != "0" ] && [ "$DAEMON_PREBUILD_RC" != "2" ]; then
    print_warning "The oscilloscope daemon did not build ahead of the restart; the start below tries again"
fi

print_info "Stopping and removing lager containers..."
# Scoped to the containers this deployment owns (lager, pigpio, and the
# legacy controller). A box may run third-party containers alongside lager
# — a management agent, a user's own services — and removing containers we
# did not create takes down infrastructure this script cannot restore.
# Update restart policy first to prevent auto-restart, then force remove.
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "
    for c in lager pigpio controller; do
        docker update --restart=no \$c 2>/dev/null || true
        docker stop \$c 2>/dev/null || true
        docker rm -f \$c 2>/dev/null || true
    done
    # Wait a moment for Docker to clean up
    sleep 2
" 2>/dev/null || true
print_success "Lager containers cleaned up"

# The build cache is dead weight only when the pre-built image is already on
# the box. On the build path it is what lets a rebuild reuse unchanged layers,
# and pruning it there unconditionally made every install a cold build. It is
# also host-wide (BuildKit's prune has no label filter), so it is cleared only
# when the image replaced was built on this box: that is lager's cache, and
# where tens of GB of it were found. A box that already ran a published image
# keeps whatever cache it has, which is not lager's.
if [ "$BOX_IMAGE_PREPULLED" = "1" ] && [ "$REPLACED_IMAGE_PUBLISHED" = "0" ]; then
    print_info "Removing the Docker build cache (the pre-built image needs no build)..."
    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker builder prune -af >/dev/null 2>&1 || true" 2>/dev/null || true
    print_success "Docker build cache removed"
else
    print_info "Keeping the Docker build cache for the next build on the box"
fi
echo ""

# Configure VPN interface if specified
if [ -n "$VPN_INTERFACE" ]; then
    print_info "Configuring VPN interface: $VPN_INTERFACE"
    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "echo 'LAGER_WG_IFACE=${VPN_INTERFACE}' > /home/${BOX_USER}/.env"
    print_success "VPN interface configured: $VPN_INTERFACE"
    echo ""
fi

if [ -n "$LAGER_BOX_IMAGE_ENV" ]; then
    print_info "Starting containers with the pre-built image..."
else
    print_info "Starting containers with the image just built..."
fi
echo ""
LAGER_REPLACED_IMAGE_ENV=""
if [ -n "$REPLACED_IMAGE_ID" ]; then
    LAGER_REPLACED_IMAGE_ENV="LAGER_REPLACED_IMAGE=${REPLACED_IMAGE_ID} "
fi
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "cd ~/box && chmod +x start_box.sh && ${LAGER_REPLACED_IMAGE_ENV}${LAGER_BOX_IMAGE_ENV}${LAGER_SKIP_BUILD_ENV}./start_box.sh${START_BOX_USB202_FLAG}"

# Reclaim the image this deploy replaced. start_box.sh has just moved the
# `lager` tag onto the new image, which leaves the previous one dangling and
# referenced by no container -- roughly 3 GB per release. The prune before the
# pre-pull above cannot reach it: back then the old image still carried the
# tag. Dangling-only (no -a), for the same reason as that one.
print_info "Removing the image this deploy replaced..."
if [ -n "$REPLACED_IMAGE_ID" ]; then
    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
        "_new=\$(docker image inspect --format '{{.Id}}' lager 2>/dev/null); if [ -n \"\$_new\" ] && [ \"\$_new\" != '${REPLACED_IMAGE_ID}' ]; then docker rmi '${REPLACED_IMAGE_ID}' >/dev/null 2>&1 || true; fi" \
        2>/dev/null || true
fi
ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "$LAGER_IMAGE_SWEEP" 2>/dev/null || true
print_success "Replaced image removed"
# --- END image and container handoff ---

echo ""
print_success "Docker containers started successfully"

# =============================================================================
# Post-Deployment Verification
# =============================================================================
if [ "$SKIP_VERIFY" = false ]; then
    echo ""
    echo -e "${BOLD}${BLUE}Post-Deployment Verification${NC}"
    echo "----------------------------------------"

    # Check container status (new setup uses single 'lager' container)
    print_info "Checking container status..."
    echo ""
    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker ps --filter 'name=lager' --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'"
    echo ""

    # Count running containers
    RUNNING_CONTAINERS=$(ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "docker ps --filter 'name=lager' --format '{{.Names}}' | wc -l")

    if [ "$RUNNING_CONTAINERS" -ge 1 ]; then
        print_success "Lager container is running"
    else
        print_warning "Expected 1 container (lager), but found ${RUNNING_CONTAINERS} running"
    fi

    # Verify restart policies
    echo ""
    print_info "Verifying auto-restart configuration..."
    ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "cd ~/box && ./verify_restart_policy.sh" || true

    # Verify instrument-access prerequisites. The deploy above hard-fails if
    # these can't be installed, so a miss here means something removed them
    # since — either way it must never scroll by silently (fresh boxes shipped
    # without instrument rules three times before this check existed).
    echo ""
    # Verify by CONTENT, not presence. A stale copy left over from an older
    # checkout passes `test -f` while missing whatever rule the update added,
    # which is exactly how a box ended up reporting a clean install with an
    # inaccessible LabJack U3.
    print_info "Verifying instrument udev rules..."
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" \
        'if [ -d ~/box/udev_rules ]; then _up=~/box/udev_rules; \
         elif [ -d ~/box/box/udev_rules ]; then _up=~/box/box/udev_rules; \
         else exit 2; fi; \
         diff -q "$_up/99-instrument.rules" /etc/udev/rules.d/99-instrument.rules >/dev/null 2>&1'; then
        print_success "Instrument udev rules present and current"
    elif ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -f /etc/udev/rules.d/99-instrument.rules"; then
        print_warning "Instrument udev rules are STALE — some instruments may not be accessible"
    else
        print_warning "Instrument udev rules MISSING — instruments will not be accessible"
    fi
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "getent group lager >/dev/null"; then
        print_success "'lager' group exists"
    else
        print_warning "'lager' group missing — the udev rules grant device access to it"
    fi
    if ssh $SSH_OPTS "${BOX_USER}@${BOX_IP}" "test -f /etc/modprobe.d/blacklist-usbtmc.conf"; then
        print_success "usbtmc blacklist present (/etc/modprobe.d/blacklist-usbtmc.conf)"
    else
        print_warning "usbtmc blacklist missing — USB-TMC instruments may hit 'Resource busy'"
    fi

    # Test lager connectivity (if lager CLI is available)
    if command -v lager &> /dev/null; then
        echo ""
        print_info "Testing Lager CLI connectivity..."

        # Retry, don't single-shot: this runs seconds after start_box.sh
        # returns, and the container is still bringing up five services
        # (python exec, hardware, debug, HTTP, MCP). A single attempt raced
        # that startup and warned on every successful install, which trained
        # everyone to ignore the one line that would report a real failure.
        LAGER_HELLO_OK=false
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            if timeout 10 lager hello --box "${BOX_IP}" &>/dev/null; then
                LAGER_HELLO_OK=true
                break
            fi
            sleep 3
        done
        if [ "$LAGER_HELLO_OK" = true ]; then
            print_success "Lager CLI can communicate with box"
        else
            print_warning "Lager CLI could not reach the box after 30s of retries"
            print_info "Check the container: ssh ${BOX_USER}@${BOX_IP} 'docker logs --tail 50 lager'"
        fi
    fi
fi

# =============================================================================
# Success Summary
# =============================================================================
echo ""
echo -e "${BOLD}${GREEN}=========================================${NC}"
echo -e "${BOLD}${GREEN}  Deployment Complete!${NC}"
echo -e "${BOLD}${GREEN}=========================================${NC}"
echo ""
echo -e "${GREEN}[OK]${NC} Box is ready to use at: ${BOX_USER}@${BOX_IP}"
echo -e "${GREEN}[OK]${NC} Deployed with sparse checkout (version: ${GIT_VERSION})"
echo -e "${GREEN}[OK]${NC} 'lager update' is available for future updates"
if [ "$HOST_CLI_STATUS" = "installed" ]; then
    echo -e "${GREEN}[OK]${NC} Host CLI: ~/.local/bin/lager (version: ${HOST_CLI_VERSION})"
else
    echo -e "${YELLOW}[WARN]${NC} Host CLI not installed: ${HOST_CLI_STATUS} - see the warning above"
fi
echo ""

# `lager install` passes --skip-add-box and prints its own next steps, with
# the box's name rather than its address; these are for a direct run.
if [ "$SKIP_ADD_BOX" != "true" ]; then
echo -e "${BOLD}Next Steps:${NC}"
echo ""
echo "1. Add box to your local .lager configuration:"
echo -e "   ${BLUE}cd your-project-directory${NC}"
echo -e "   ${BLUE}lager boxes add --name my-box --ip ${BOX_IP} --user ${BOX_USER}${NC}"
echo ""
echo "2. Test connectivity:"
echo -e "   ${BLUE}lager hello --box ${BOX_IP}${NC}"
echo ""
echo "3. List available instruments (if connected):"
echo -e "   ${BLUE}lager instruments --box ${BOX_IP}${NC}"
echo ""
echo "4. Create nets for your hardware:"
echo -e "   ${BLUE}lager nets add <net-name> <role> <channel> <address> --box ${BOX_IP}${NC}"
echo ""

echo "5. Update box code in the future:"
echo -e "   ${BLUE}lager update --box ${BOX_IP}${NC}"
if [ -n "$FORK" ]; then
    echo -e "   ${BLUE}lager update --box ${BOX_IP} --fork ${FORK} --version ${GIT_VERSION}${NC}"
else
    echo -e "   ${BLUE}lager update --box ${BOX_IP} --version ${GIT_VERSION}${NC}"
fi
echo ""
fi

# Offer to add to .lager config (unless --skip-add-box was passed)
if [ "$SKIP_ADD_BOX" != "true" ] && [ -f ".lager" ]; then
    echo -e "${YELLOW}Would you like to add this box to .lager in the current directory?${NC}"
    echo -n "Enter box name (or press Enter to skip): "
    read BOX_NAME

    if [ -n "$BOX_NAME" ]; then
        # Check if lager CLI is available
        if command -v lager &> /dev/null; then
            if lager boxes add --name "$BOX_NAME" --ip "${BOX_IP}" --user "${BOX_USER}"; then
                print_success "Added '${BOX_NAME}' to .lager configuration"
                echo ""
                echo "You can now use:"
                echo -e "   ${BLUE}lager hello --box ${BOX_NAME}${NC}"
            else
                print_warning "Failed to add to .lager - you may need to add manually"
            fi
        else
            print_warning "Lager CLI not found - add manually to .lager"
        fi
    fi
fi

if [ "$SKIP_ADD_BOX" != "true" ]; then
    echo ""
    echo -e "${GREEN}Happy testing!${NC}"
    echo ""
fi

# Last line: see deploy_exit_check.
DEPLOY_FINISHED=1
