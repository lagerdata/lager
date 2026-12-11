#!/bin/bash

# Script to build and start box Docker containers WITHOUT the controller container
# The Python container now includes all necessary services:
# - Python Execution Service (port 5000) - replaces controller's /python endpoint
# - Debug Service (port 8765) - embedded debugging
# - UART HTTP+WebSocket Server (port 9000) - serial communication
#
# Usage: ./start_box.sh [--no-publish | --publish] [--preflight]
# Run this script from the box directory after copying code to the box device
#
# --preflight decides the publish mode and checks that no other container holds
# a host port lager would publish, then exits without touching any container:
# 0 when the start can proceed, 5 on a port conflict. Installers run it before
# they stop the running lager container, so a conflict leaves the box serving.
#
# --no-publish (or LAGER_NO_PUBLISH=1) skips publishing the container's
# service ports on the host: the container is reachable only on the lagernet
# Docker network. Use this when a reverse proxy on the same network owns the
# host ports and forwards traffic to this container.
#
# The chosen mode persists: --no-publish writes a marker file so later runs
# without flags keep the container lagernet-only (an update script that
# doesn't know about the proxy would otherwise republish the ports and
# collide with it). --publish clears the marker and returns to the default.
#
# With neither flag and no marker, a container on lagernet that already
# publishes lager's API ports on the host is taken to be such a proxy, and the
# mode becomes --no-publish (marker written). Without that, a reinstall on a
# box whose marker had been deleted republished the ports, collided with the
# proxy, and left the box with no lager container.
#
# --with-usb202 / --without-usb202 turn the MCC USB-202 library on or off for
# this box. It is left out of the image by default (see box.Dockerfile); the
# choice persists in /etc/lager/with_usb202 so every later build keeps it, and
# a box that has it on always builds, because the pre-built image lacks it.

set -e

NO_PUBLISH="${LAGER_NO_PUBLISH:-}"
WITH_USB202_ARG=""
EXPLICIT_PUBLISH=""
PREFLIGHT=""
for arg in "$@"; do
    case "$arg" in
        --no-publish) NO_PUBLISH=1 ;;
        --publish) EXPLICIT_PUBLISH=1 ;;
        --preflight) PREFLIGHT=1 ;;
        --with-usb202) WITH_USB202_ARG=1 ;;
        --without-usb202) WITH_USB202_ARG=0 ;;
    esac
done

# --- BEGIN single-instance guard (extracted verbatim by test/unit/box/test_authorized_keys_sync.py) ---
# Only one start_box.sh may run at a time. Concurrent copies race each other:
# competing `docker run`s, and (historically) multiple key-sync loops appending
# to authorized_keys at once. Orphaned copies also accumulate across restarts,
# so boxes have been found running ten-plus instances at once.
#
# The lock is an fd held for this process's lifetime and released by the kernel
# when it exits, so a killed or crashed run can never leave a stale lock behind
# (a PID file can). fd 9 is explicit rather than flock(1)'s own fd because the
# background poller below inherits open descriptors — it closes fd 9 with `9>&-`
# so a long-lived poller cannot pin the lock after this script exits.
#
# Failure to open the lock file is a warning, never fatal: this script's
# standing rule is that environmental problems must not stop a box coming up.
# Overridable only so the unit tests can lock a temp path instead of the real
# one; production always uses the default.
LOCK_FILE="${LAGER_START_BOX_LOCK:-/tmp/lager-start-box.lock}"
if ( : >>"$LOCK_FILE" ) 2>/dev/null; then
    exec 9>>"$LOCK_FILE"
    if command -v flock >/dev/null 2>&1; then
        if ! flock -n 9; then
            echo "ERROR: another start_box.sh is already running (lock: $LOCK_FILE)."
            echo "       Wait for it to finish, or stop it and retry."
            exit 1
        fi
        # Read by the ssh-sync block below: only a run that holds this lock
        # knows that no other start_box.sh is running right now.
        _START_LOCK_HELD=1
    else
        echo "[WARNING] flock not found — cannot enforce single-instance startup."
    fi
else
    echo "[WARNING] Could not open $LOCK_FILE; single-instance guard disabled."
fi
# --- END single-instance guard ---

NO_PUBLISH_MARKER="/etc/lager/no_publish"
# --publish clears the marker only once the port preflight has passed (see
# "port preflight"): a refused start, or a --preflight run, changes nothing.
if [ -n "$EXPLICIT_PUBLISH" ]; then
    NO_PUBLISH=""
elif [ -z "$NO_PUBLISH" ] && [ -f "$NO_PUBLISH_MARKER" ]; then
    NO_PUBLISH=1
    echo "Keeping previous --no-publish mode (marker: $NO_PUBLISH_MARKER; pass --publish to publish ports again)"
fi
if [ -n "$NO_PUBLISH" ]; then
    touch "$NO_PUBLISH_MARKER" 2>/dev/null || \
        echo "[WARNING] Could not write $NO_PUBLISH_MARKER — no-publish mode will not survive a plain restart"
fi

# --- BEGIN usb202 option (extracted verbatim by test/unit/box/test_usb202_option.py) ---
# The marker records the box's choice; an explicit flag changes it. Written
# best effort like the no_publish marker: if it cannot be written the flag
# still applies to this run.
USB202_MARKER="${LAGER_USB202_MARKER:-/etc/lager/with_usb202}"
if [ "$WITH_USB202_ARG" = "1" ]; then
    touch "$USB202_MARKER" 2>/dev/null || \
        echo "[WARNING] Could not write $USB202_MARKER: USB-202 support will not survive the next update"
elif [ "$WITH_USB202_ARG" = "0" ]; then
    rm -f "$USB202_MARKER" 2>/dev/null || true
fi
if [ "$WITH_USB202_ARG" = "1" ] || { [ -z "$WITH_USB202_ARG" ] && [ -f "$USB202_MARKER" ]; }; then
    WITH_USB202=1
else
    WITH_USB202=0
fi
# --- END usb202 option ---

# Ensure standard paths are available (needed when run via SSH or cron)
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Verify Docker is available
if ! command -v docker &> /dev/null; then
    echo "ERROR: Docker is not installed or not in PATH"
    echo ""
    echo "Please install Docker first:"
    echo "  sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2"
    echo "  sudo usermod -aG docker \$USER"
    echo "  # Log out and back in, then try again"
    exit 1
fi

echo "========================================"
echo "Building and starting Lager box"
echo "(Controller container is NO LONGER NEEDED)"
echo "========================================"
echo ""

# Check if docker network exists, create if not
if ! docker network inspect lagernet >/dev/null 2>&1; then
    echo "Creating docker network 'lagernet'..."
    docker network create lagernet
    echo ""
fi

# --- BEGIN gateway co-residence (extracted verbatim by test/unit/box/test_gateway_coresidence.py) ---
# The API ports a gateway in front of lager publishes. If another container on
# lagernet already holds one of them, lager must not publish its own.
LAGER_CORE_PORTS="5000 8080 8765 9000"

# "<host port> <container>" for each host port that a running container other
# than lager publishes, one per line, ranges expanded. The old lager container
# is excluded because this run replaces it.
_host_port_holders() {
    docker ps --format '{{.Names}}|{{.Ports}}' 2>/dev/null | while IFS='|' read -r _hph_name _hph_ports; do
        [ "$_hph_name" = "lager" ] && continue
        printf '%s\n' "$_hph_ports" | tr ',' '\n' \
            | sed -nE 's/.*:([0-9]+(-[0-9]+)?)->.*/\1/p' \
            | while read -r _hph_range; do
                _hph_p=${_hph_range%-*}
                _hph_hi=${_hph_range#*-}
                while [ "$_hph_p" -le "$_hph_hi" ]; do
                    echo "$_hph_p $_hph_name"
                    _hph_p=$((_hph_p + 1))
                done
            done
    done | sort -u
}

# The container holding host port $1, looked up in _host_port_holders output $2.
_holder_of() {
    printf '%s\n' "$2" | awk -v p="$1" '$1 == p { print $2; exit }'
}

_on_lagernet() {
    _ol_nets=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$1" 2>/dev/null) || return 1
    case " $_ol_nets " in
        *" lagernet "*) return 0 ;;
    esac
    return 1
}

# "<port> <container>" for each of the given host ports another container holds.
_port_conflicts() {
    _pc_holders=$(_host_port_holders)
    for _pc_p in "$@"; do
        _pc_h=$(_holder_of "$_pc_p" "$_pc_holders")
        if [ -n "$_pc_h" ]; then
            echo "$_pc_p $_pc_h"
        fi
    done
    return 0
}

_report_port_conflicts() {
    echo ""
    echo "ERROR: host ports that lager publishes are already in use:"
    printf '%s\n' "$1" | while read -r _rpc_p _rpc_h; do
        echo "  port $_rpc_p: container '$_rpc_h'"
    done
    echo ""
    echo "  No container was stopped. If that container is a gateway that forwards"
    echo "  to lager, start lager with --no-publish. Otherwise stop it and run again."
}

if [ -z "$NO_PUBLISH" ] && [ -z "$EXPLICIT_PUBLISH" ]; then
    _cr_holders=$(_host_port_holders)
    for _cr_p in $LAGER_CORE_PORTS; do
        _cr_h=$(_holder_of "$_cr_p" "$_cr_holders")
        if [ -n "$_cr_h" ] && _on_lagernet "$_cr_h"; then
            NO_PUBLISH=1
            echo "Host port $_cr_p is published by '$_cr_h', a container on lagernet in front of lager."
            echo "Starting in --no-publish mode: that container forwards to lager over lagernet."
            touch "$NO_PUBLISH_MARKER" 2>/dev/null || \
                echo "[WARNING] Could not write $NO_PUBLISH_MARKER — no-publish mode will not survive a plain restart"
            break
        fi
    done
fi

if [ -n "$PREFLIGHT" ]; then
    if [ -z "$NO_PUBLISH" ]; then
        _pf_conflicts=$(_port_conflicts $LAGER_CORE_PORTS)
        if [ -n "$_pf_conflicts" ]; then
            _report_port_conflicts "$_pf_conflicts"
            exit 5
        fi
    fi
    echo "Preflight OK (publish mode: $([ -n "$NO_PUBLISH" ] && echo no-publish || echo publish))"
    exit 0
fi
# --- END gateway co-residence ---

# Check for J-Link installation (searches for any version)
echo "Checking for J-Link GDB Server..."

# Use current user's home directory (works for any username)
BASE_DIR="$HOME"

THIRD_PARTY_DIR="$BASE_DIR/third_party"

# Search for any J-Link installation (version-agnostic)
JLINK_FOUND=false
if [ -d "$THIRD_PARTY_DIR" ]; then
    # Look for any directory matching JLink* pattern
    for dir in "$THIRD_PARTY_DIR"/JLink*; do
        if [ -d "$dir" ] && [ -f "$dir/JLinkGDBServerCLExe" ]; then
            echo "[OK] J-Link found at $dir"
            JLINK_FOUND=true
            break
        fi
    done
fi

if [ "$JLINK_FOUND" = false ]; then
    echo "[WARNING] J-Link not found (optional - OpenOCD is used otherwise)"
    echo ""
    echo "  J-Link was already installed by the deployment script if available."
    echo "  Without it, SEGGER J-Link probes will not work; OpenOCD ships in"
    echo "  the container and drives ST-Link, CMSIS-DAP and FTDI probes."
    echo ""
    echo "  To verify J-Link installation manually:"
    echo "    ls -la $THIRD_PARTY_DIR/JLink*"
    echo ""
fi
echo ""

# --- BEGIN pre-built image (extracted verbatim by test/unit/box/test_prebuilt_image.py) ---
# A rejected image is ~1 GB; do not leave it parked on the box.
discard_prebuilt_box_image() {
    docker rmi "$1" >/dev/null 2>&1 || true
}

# Pull the pre-built box image named by LAGER_BOX_IMAGE and promote it to the
# local `lager` tag. Returns non-zero for EVERY miss, and the caller then falls
# through to the build below.
#
# That bias is deliberate and load-bearing. The local build is slow but has
# always produced something that runs; the new failure mode a pull introduces
# is a box that comes up FAST AND BROKEN, which on a real box is strictly worse
# than slow. Never trade the second for the first.
#
# The premise that makes a CI-built image interchangeable with a box-built one:
# everything box-specific -- PicoScope, SEGGER, /etc/lager, customer binaries,
# the cargo/npm volumes -- is bind-mounted at `docker run` time below, never
# COPY'd into the image.
use_prebuilt_box_image() {
    local ref="${LAGER_BOX_IMAGE:-}"
    local want="${LAGER_BOX_IMAGE_VERSION:-}"
    local platform cfg rc label tmp

    # Pull by digest, never by tag -- enforced by shape rather than by trust.
    # A tag is mutable: between resolving it and pulling it the tag can move,
    # so two boxes installed minutes apart could run different bytes with
    # nothing on either recording which. A caller holding only a tag has not
    # resolved it, and resolving it is not this script's job.
    case "$ref" in
        *@sha256:*) ;;
        *)
            echo "  LAGER_BOX_IMAGE is not a digest reference (no @sha256:); building instead."
            return 1
            ;;
    esac

    # An image that cannot be checked against anything is not worth pulling.
    if [ -z "$want" ]; then
        echo "  LAGER_BOX_IMAGE_VERSION is unset, so the image cannot be verified; building instead."
        return 1
    fi

    echo "[1/1] Pulling pre-built Lager Box image..."
    echo "      ${ref}"

    # The published manifest is single-platform amd64 and is NOT a multi-arch
    # index, so there is nothing for docker to negotiate against: without an
    # explicit --platform a non-amd64 host pulls the amd64 image anyway, tags
    # it `lager`, and the container dies with `exec format error`. This is
    # defence in depth, not support for another architecture -- a box is
    # documented x86-64 only, and box.Dockerfile fetches LabJack from
    # hardcoded x64 URLs regardless. It makes an unsupported host fail
    # cleanly at the manifest instead of confusingly at container start.
    platform="linux/$(dpkg --print-architecture 2>/dev/null || uname -m)"

    # Pull through a THROWAWAY, empty docker config so the request goes out
    # anonymously. The image is public, and inheriting the box's ambient
    # credentials makes the pull depend on state that has nothing to do with
    # this feature: a box that ever logged in to ghcr.io for something else
    # sends those credentials, GHCR evaluates them against *this* repository
    # rather than falling back to anonymous, and returns `denied: denied` for a
    # package anyone can read. Observed on a real workstation, not theorised.
    #
    # Safe here because nothing on a box uses a docker *context* -- it talks to
    # the default local socket, the same way the `docker build` below does.
    cfg=$(mktemp -d) || return 1
    if command -v timeout >/dev/null 2>&1; then
        timeout 300 docker --config "$cfg" pull --platform "$platform" "$ref" && rc=0 || rc=$?
    else
        docker --config "$cfg" pull --platform "$platform" "$ref" && rc=0 || rc=$?
    fi
    # The exit status is captured before the cleanup so a failed pull is still
    # classifiable, and the directory goes away either way.
    rm -rf "$cfg"
    if [ "$rc" -ne 0 ]; then
        echo "  Pull failed (exit ${rc}); building instead."
        return 1
    fi

    # The verification is the reason this function exists. A local build is
    # provably made from the tree the box just checked out; a pulled image
    # carries no such proof, and the post-deploy check only ever confirms that
    # *a* container is running -- it would report success on a box serving the
    # wrong version entirely. So the image has to claim, in a label the
    # publisher stamps from the tag it actually built, to be what was asked for.
    label=$(docker image inspect \
        --format '{{index .Config.Labels "org.opencontainers.image.version"}}' \
        "$ref" 2>/dev/null) || label=""

    # A Go template indexing a missing key prints the literal `<no value>`.
    # An image carrying no label at all is rejected too: images published
    # before the labelling workflow landed are indistinguishable from an image
    # built from anything at all, and "no evidence" is not "good evidence".
    if [ -z "$label" ] || [ "$label" = "<no value>" ]; then
        echo "  Pulled image carries no version label; discarding it and building instead."
        discard_prebuilt_box_image "$ref"
        return 1
    fi
    if [ "$label" != "$want" ]; then
        echo "  Pulled image claims ${label}, expected ${want}; discarding it and building instead."
        discard_prebuilt_box_image "$ref"
        return 1
    fi

    if ! docker tag "$ref" lager; then
        echo "  Could not tag the pulled image as 'lager'; discarding it and building instead."
        discard_prebuilt_box_image "$ref"
        return 1
    fi

    # Drop the digest reference now that `lager` points at the image. Leaving
    # it attached is what would stop `docker image prune -f` from EVER
    # reclaiming a superseded image: prune removes only images with no
    # references left, so a lingering digest ref parks every old ~1 GB release
    # on the box permanently.
    docker rmi "$ref" >/dev/null 2>&1 || true

    # Record WHERE the running image came from. /etc/lager/build-hash cannot
    # answer this -- it hashes the box's own tree, which reads identically
    # whether the image was built here or pulled. Best-effort: nothing gates on
    # this file, and /etc/lager may not exist yet on a standalone run (the
    # deployment script creates it, and the check below requires it anyway).
    if [ -d /etc/lager ]; then
        if tmp=$(mktemp /etc/lager/.image-source.XXXXXX 2>/dev/null); then
            if printf 'ghcr:%s\n' "${ref##*@}" > "$tmp" 2>/dev/null \
                && chmod 644 "$tmp" 2>/dev/null; then
                mv -f "$tmp" /etc/lager/image-source 2>/dev/null || rm -f "$tmp"
            else
                rm -f "$tmp"
            fi
        fi
    fi

    return 0
}
# --- END pre-built image ---

# 1. Obtain the Lager box container image
# LAGER_SKIP_BUILD lets a caller that already built the image (e.g. `lager
# update`, which builds it in its own step with full error reporting) skip the
# redundant rebuild here and go straight to starting the container. Standalone
# and deployment runs leave it unset, so they still build.
#
# LAGER_BOX_IMAGE names a pre-built image to pull instead of building. It must
# be an immutable digest reference, and LAGER_BOX_IMAGE_VERSION must carry the
# release tag the image is required to claim. `lager install` sets both after
# resolving the tag on the operator's machine. Any miss falls through to the
# build: a slow install that works beats a fast one that does not.
#
# Note the errexit subtlety -- `use_prebuilt_box_image` is called as an `elif`
# condition, which suppresses `set -e` for its whole body. That is exactly what
# lets a failed pull fall through instead of killing the deploy, and it is also
# why every step inside it checks its own status explicitly.
# The published image is built without the USB-202 library, so a box that
# has it on never pulls.
if [ -n "${LAGER_BOX_IMAGE:-}" ] && [ "$WITH_USB202" = "1" ]; then
    echo "  USB-202 support is on for this box; building instead of pulling the pre-built image."
    LAGER_BOX_IMAGE=""
fi
if [ -n "${LAGER_SKIP_BUILD:-}" ]; then
    echo "[1/1] Skipping build (LAGER_SKIP_BUILD set; image already built by caller)"
    IMAGE_SOURCE_DESC="supplied by the caller"
    if ! docker image inspect lager >/dev/null 2>&1; then
        echo "ERROR: LAGER_SKIP_BUILD is set but no 'lager' image exists to start."
        echo "       Re-run without LAGER_SKIP_BUILD to build it."
        exit 1
    fi
elif [ -n "${LAGER_BOX_IMAGE:-}" ] && use_prebuilt_box_image; then
    echo "Pre-built image verified and tagged 'lager'; no build needed."
    IMAGE_SOURCE_DESC="pulled from the registry"
else
    echo "[1/1] Building Lager Box container..."
    cd "${SCRIPT_DIR}/lager"
    # box.Dockerfile uses `# syntax=` + `RUN --mount=type=cache` (build cache for
    # the cargo/pip layers), which require BuildKit. Docker >= 23 enables it by
    # default; force it on so this path also works on 18.09–22 boxes and never
    # falls back to the legacy builder (which errors on `--mount`).
    DOCKER_BUILDKIT=1 docker build --build-arg "LAGER_USB202=$WITH_USB202" -f docker/box.Dockerfile -t lager .
    echo "Lager Box container built successfully!"
    IMAGE_SOURCE_DESC="built on this box"
    # Clear any registry provenance left by an earlier pull. Without this the
    # file outlives the image it describes: a box that pulled once and then
    # rebuilt would keep claiming to run registry bytes it no longer runs,
    # which is worse than recording nothing at all. `lager update` avoids the
    # same trap by always writing one of ghcr:/local:, but it computes a build
    # hash to write and this path has none, so the honest record is no record.
    rm -f /etc/lager/image-source 2>/dev/null || true
fi
echo ""

echo "========================================"
echo "Container image ready"
echo "========================================"
echo ""
# Say where it came from rather than asserting a build. Two of the three
# branches above do not build, and reporting "built successfully" after a pull
# is the kind of small untruth that costs someone an hour during an incident.
echo "Image 'lager' (${IMAGE_SOURCE_DESC}) -- Python Execution, Debug and UART services"
echo ""

echo "========================================"
echo "Starting container..."
echo "========================================"
echo ""

# Start Lager box container in background
echo "[1/1] Starting Lager Box container..."
cd "${SCRIPT_DIR}/lager"

# Check if /etc/lager directory exists
if [ ! -d /etc/lager ]; then
    echo "[WARNING] /etc/lager directory does not exist!"
    echo "  Please run the deployment script first:"
    echo "    ./deployment/setup_and_deploy_box.sh <box-ip>"
    echo ""
    echo "  Or create it manually with:"
    echo "    sudo mkdir -p /etc/lager"
    echo "    sudo chown -R \$(whoami):\$(id -gn) /etc/lager"
    echo ""
    exit 1
fi

# Initialize saved_nets.json if it doesn't exist. No sudo needed: /etc/lager is
# owned by www-data (the container's uid) and group-writable by this user, which
# `lager install` / `lager update` set up. On a box whose /etc/lager predates
# that (owner-only 33:33 755), this and every box_config render below fail —
# run `lager update --box <BOX>` to repair the permissions.
if [ ! -f /etc/lager/saved_nets.json ]; then
    echo "Initializing /etc/lager/saved_nets.json..."
    echo "[]" > /etc/lager/saved_nets.json
    chmod 666 /etc/lager/saved_nets.json
fi

# --- BEGIN secret-file ownership (extracted verbatim by test/unit/box/test_secret_file_ownership.py) ---
# Secrets must not be group/world-readable, and the runtime must still be able
# to read them. Both halves matter, and enforcing only the first is what broke
# a box in the field.
#
# Mode 0600 grants the OWNER alone. Everything that reads these files runs as
# uid 33 inside the container, so 0600 is only safe once uid 33 owns the file.
# On a box where the file had been copied in by hand it was owned by the host
# login user instead — this script runs as that user, so its chmod SUCCEEDED
# and instantly locked the runtime out of its own secrets. The executor caught
# the PermissionError and injected an empty secret set, so the failure was
# silent; the box just stopped having secrets.
#
# The old loop had the diagnostics exactly backwards: it warned when chmod
# failed (the HEALTHY case — the file already belongs to uid 33 and only the
# container can chmod it) and said nothing when chmod succeeded (the case that
# creates the lockout).
#
# Order is chmod-then-chown on purpose. Once the file belongs to uid 33 this
# user can no longer chmod it, so setting the mode while we are still the owner
# reaches the target state in one pass; doing it the other way round leaves the
# mode for the container to fix on its next load.
#
# mcp_token is the MCP server's optional bearer token (`lager box-config
# mcp-token`). The container writes it as uid 33, so it is normally already
# right; it is listed for the copy placed by hand or restored from a backup. A
# token file the server cannot read does not open the MCP port -- the server
# refuses every request -- so the warning below is the operator's explanation.
LAGER_SECRET_FILES="${LAGER_SECRET_FILES:-/etc/lager/org_secrets.json /etc/lager/secret_key /etc/lager/mcp_token}"
# uid 33 is www-data, the user the container runs as. Hardcoded because it is
# baked into the container image, not discovered at runtime.
LAGER_CONTAINER_UID="${LAGER_CONTAINER_UID:-33}"

# `find -uid` / `-perm` rather than `stat`, whose flags differ between GNU and
# BSD; this keeps the block runnable off-box by its unit test.
_owned_by_container_uid() {
    [ -n "$(find "$1" -maxdepth 0 -uid "$LAGER_CONTAINER_UID" 2>/dev/null)" ]
}

_normalize_secret_files() {
    for secret_file in $LAGER_SECRET_FILES; do
        [ -f "$secret_file" ] || continue

        # Succeeds only while this user still owns the file; a no-op once it
        # belongs to uid 33, which is the state we are trying to reach.
        chmod 600 "$secret_file" 2>/dev/null || true

        if ! _owned_by_container_uid "$secret_file"; then
            # sudo first: the box's NOPASSWD grant covers chown, and this is
            # the path that repairs a hand-copied file automatically. `-n` so a
            # box without the grant fails immediately instead of waiting for a
            # password nobody is there to type. Plain chown covers the case
            # where this script is already running as root.
            sudo -n chown "$LAGER_CONTAINER_UID:$LAGER_CONTAINER_UID" "$secret_file" 2>/dev/null \
                || chown "$LAGER_CONTAINER_UID:$LAGER_CONTAINER_UID" "$secret_file" 2>/dev/null \
                || true
        fi

        # Still not ours, and now unreadable by anyone but its owner: the
        # runtime cannot read its own secrets. Loud, because the symptom
        # otherwise is silently-absent secrets rather than an error.
        if ! _owned_by_container_uid "$secret_file" \
            && [ -n "$(find "$secret_file" -maxdepth 0 -perm 600 2>/dev/null)" ]; then
            echo ""
            echo "  ============================================================"
            echo "  WARNING: the container cannot read $secret_file"
            echo "  ============================================================"
            echo "  It is mode 0600 but not owned by uid $LAGER_CONTAINER_UID, which is the user"
            echo "  the container runs as. Secret injection will be EMPTY and any"
            echo "  in-container reader will fail with 'Permission denied'."
            echo ""
            echo "  Fix it with:"
            echo "    sudo chown $LAGER_CONTAINER_UID:$LAGER_CONTAINER_UID $secret_file && sudo chmod 600 $secret_file"
            echo ""
            echo "  \`lager update\` also repairs this automatically."
            echo "  ============================================================"
            echo ""
        fi
    done
}
_normalize_secret_files
# --- END secret-file ownership ---

# --- BEGIN run-record ownership (extracted verbatim by test/unit/box/test_run_record_ownership.py) ---
# Every `lager python` run writes a record under /etc/lager/run_records, as
# uid 33. Lager creates the directory itself on the first run, so normally it is
# already right. It goes wrong when something else creates it first: a
# collector turning on collected mode by hand does `sudo mkdir` and writes
# policy.json, the directory belongs to root, and the container cannot create
# open/ inside it. A collected box refuses every run it cannot record, so such a
# box stops running scripts entirely.
#
# The repair is the root-owned helper `lager install` puts in place and grants
# by exact path: it re-owns /etc/lager to uid 33, skipping authorized_keys.d.
# Not a `sudo chown -R`, which is deliberately never granted (see the helper's
# header). Run only when something under the records root is not uid 33's, so a
# healthy box never touches sudo here. The collector contract already requires
# it to run as uid 33 or root, so this cannot lock out a collector that
# follows it.
LAGER_RUN_RECORDS_ROOT="${LAGER_RUN_RECORDS_ROOT:-/etc/lager/run_records}"
LAGER_ETC_PERMS_HELPER="${LAGER_ETC_PERMS_HELPER:-/usr/local/lib/lager/etc_lager_perms.sh}"

_run_records_foreign() {
    [ -n "$(find "$LAGER_RUN_RECORDS_ROOT" ! -uid "${LAGER_CONTAINER_UID:-33}" -print 2>/dev/null | head -n 1)" ]
}

_normalize_run_records_dir() {
    [ -d "$LAGER_RUN_RECORDS_ROOT" ] || return 0
    _run_records_foreign || return 0
    sudo -n "$LAGER_ETC_PERMS_HELPER" >/dev/null 2>&1 || true
    if _run_records_foreign; then
        echo ""
        echo "  ============================================================"
        echo "  WARNING: the container cannot write $LAGER_RUN_RECORDS_ROOT"
        echo "  ============================================================"
        echo "  Something under it is not owned by uid ${LAGER_CONTAINER_UID:-33}, the user the"
        echo "  container runs as. Runs go unrecorded, and a box in collected"
        echo "  mode refuses every lager python run."
        echo ""
        echo "  Fix it with:"
        echo "    sudo chown -R ${LAGER_CONTAINER_UID:-33}:${LAGER_CONTAINER_UID:-33} $LAGER_RUN_RECORDS_ROOT"
        echo "  ============================================================"
        echo ""
    fi
}
_normalize_run_records_dir
# --- END run-record ownership ---

# --- BEGIN authorized-keys sync (extracted verbatim by test/unit/box/test_authorized_keys_sync.py) ---
# Publish SSH keys from the key directory into ~/.ssh/authorized_keys.
#
# ONE key directory: /etc/lager/authorized_keys.d, durable across reboots. An
# external key manager — e.g. a control plane completing a first-time install
# from inside the container, before it has any SSH access to the box — drops
# <name>.pub files there via the /etc/lager bind mount, and this loop publishes
# them within ~5s. That is the bootstrap path and it must keep working.
#
# MARKER-BLOCK CONVENTION. This loop owns only the lines between the two
# sentinels below, and rewrites that region wholesale on every pass:
#   * deleting a .pub now actually REVOKES the key (the old append-only sync
#     could add keys but never remove them),
#   * a key can never be appended twice, so concurrent passes cannot duplicate
#     lines the way the old grep-then-append race did.
# Lines OUTSIDE the block are preserved, which is what keeps keys installed by
# `lager ssh-setup` / ssh-copy-id / cloud-init — which never create a .pub
# here — from being revoked by this loop. The one exception is adoption: a
# loose copy of a key we are about to publish is dropped, so the block is the
# single source for it (see the rebuild comment below).
#
# Any other system that manages this file must claim its OWN distinct sentinel
# pair. Two managers sharing one pair would each rebuild the other's region
# from its own source and fight on every pass.
#
# Distinct pairs are necessary but NOT sufficient: adoption has to stop at
# another manager's block too. A peer publishing from this same key directory
# has every one of our staged keys in its region, so adopting across the whole
# file emptied that region on every pass — and the peer, following the same
# rule, emptied ours right back. Whichever ran more often looked like the only
# working publisher. So: never delete inside a region another manager has
# marked, and let it revoke its own entries from its own source.
_AK_BEGIN="# BEGIN LAGER MANAGED KEYS (managed by start_box.sh — do not edit by hand)"
_AK_END="# END LAGER MANAGED KEYS"

# Overridable only so the unit tests can point it at a temp dir; production
# always uses the default.
LAGER_AUTHORIZED_KEYS_D="${LAGER_AUTHORIZED_KEYS_D:-/etc/lager/authorized_keys.d}"

_sync_authorized_keys() {
    local auth_keys="$HOME/.ssh/authorized_keys"
    local keys_dir="$LAGER_AUTHORIZED_KEYS_D"

    # A MISSING key directory is ambiguous — a transient /etc/lager mount or
    # permissions problem looks identical to "no keys" — so do nothing rather
    # than risk revoking every managed key. An existing but EMPTY directory is
    # unambiguous and does revoke, which is the point of the rebuild.
    [ -d "$keys_dir" ] || return 0

    mkdir -p "$HOME/.ssh" 2>/dev/null && chmod 700 "$HOME/.ssh" 2>/dev/null
    [ -f "$auth_keys" ] || { touch "$auth_keys" && chmod 600 "$auth_keys"; }

    local staged tmp count
    staged=$(mktemp) || return 0
    tmp=$(mktemp "$HOME/.ssh/.authorized_keys.XXXXXX") || { rm -f "$staged"; return 0; }
    chmod 600 "$tmp"

    (
        shopt -s nullglob
        for f in "$keys_dir"/*.pub; do
            [ -f "$f" ] || continue
            # Read line-by-line instead of `cat`: a .pub with no trailing
            # newline (common in generated files) would otherwise run straight
            # into the next key's line and corrupt both entries. The
            # `|| [ -n "$ak_line" ]` clause is what emits that final
            # newline-less line.
            while IFS= read -r ak_line || [ -n "$ak_line" ]; do
                case "$ak_line" in ''|\#*) continue ;; esac
                printf '%s\n' "$ak_line"
            done < "$f"
        done
    ) | awk '!seen[$0]++' > "$staged"

    # Rebuild in two parts:
    #  1. every line outside our block, minus any LOOSE line that is itself a
    #     currently-staged key. Dropping those adopts copies that a previous
    #     append-only sync left loose in the file, and collapses the duplicate
    #     lines that the old race produced — without touching keys we do not
    #     manage (they are not in the key directory, so they are not dropped).
    #     Lines inside another manager's marked region are printed untouched,
    #     staged or not: that region is its source of truth, not ours. An
    #     unterminated foreign BEGIN therefore preserves the rest of the file,
    #     which is the safe direction for a truncated or hand-edited file.
    #  2. our block, regenerated from the key directory.
    # The staged keys are loaded in BEGIN rather than with the usual two-file
    # `NR == FNR` idiom: when the key directory is empty the staged file is
    # empty too, and `NR == FNR` then stays true for every line of the SECOND
    # file — which swallows the whole of authorized_keys and revokes keys we do
    # not manage. Reading it here keeps the empty case correct.
    if ! awk -v b="$_AK_BEGIN" -v e="$_AK_END" -v staged_file="$staged" '
            BEGIN { while ((getline line < staged_file) > 0) staged[line] = 1 }
            $0 == b { inblock = 1; next }
            $0 == e { inblock = 0; next }
            inblock { next }
            /^# BEGIN .* MANAGED KEYS/ { foreign = 1; print; next }
            /^# END .* MANAGED KEYS/ { foreign = 0; print; next }
            foreign { print; next }
            ($0 in staged) { next }
            { print }
        ' "$auth_keys" > "$tmp"; then
        rm -f "$staged" "$tmp"
        return 0
    fi
    if [ -s "$staged" ]; then
        { printf '%s\n' "$_AK_BEGIN"; cat "$staged"; printf '%s\n' "$_AK_END"; } >> "$tmp"
    fi

    # No-op passes must not churn the file (this runs every 5 seconds).
    if cmp -s "$tmp" "$auth_keys"; then
        rm -f "$staged" "$tmp"
        return 0
    fi

    count=$(wc -l < "$staged" | tr -d '[:space:]')
    chmod 600 "$tmp"
    # Rename, never rewrite in place: sshd must only ever see a complete file.
    # Same directory, so this is atomic.
    if mv -f "$tmp" "$auth_keys"; then
        echo "  Rebuilt authorized_keys from $keys_dir ($count managed key(s))"
    else
        rm -f "$tmp"
    fi
    rm -f "$staged"
    return 0
}
# --- END authorized-keys sync ---

echo "Syncing SSH authorized keys..."
_sync_authorized_keys

# Background poller: publishes keys written to the key directory while the box
# is running (e.g. during a control-plane-driven first install, which waits a
# few seconds for exactly this). The single-instance guard at the top of this
# script means only one poller can be started. A poller outlives its parent, so
# this block also stops every poller a PREVIOUS run left behind.
#
# `9>&-` closes the inherited single-instance lock fd — without it this
# long-lived child would hold the lock forever and every later start_box.sh
# would refuse to run.
# --- BEGIN ssh-sync pid file (extracted verbatim by test/unit/box/test_authorized_keys_sync.py) ---
# Per login user, and overridable. /tmp is sticky, so a PID file this user
# cannot remove is one a DIFFERENT login user wrote -- and `rm -f` forgives a
# missing file, not EPERM. Under `set -e` that ended the whole script, after
# the old containers were already gone, leaving the box with no lager
# container at all. An install as a second account failed exactly there, and
# so did the next install back as the first account.
#
# A per-uid name means two accounts never contend for one path. Every step
# here still warns and continues rather than aborting, because a poller that
# does not start is a missed key sync, while a script that exits here is a box
# with nothing running on it.
#
# The PID file alone is not enough to find an old poller. It names one process,
# so a poller whose entry was overwritten without being killed is invisible to
# every later run, and `lager uninstall` never read it at all. Such a poller
# keeps rebuilding lager's block from the key directory for as long as the box
# stays up. If /etc/lager is later recreated holding only the reinstalling
# machine's key, it revokes every other managed key within 5 s.
#
# So the poller runs under a fixed argv[0], the marker, and every run (and
# `lager uninstall`, which uses the same name) stops ALL marked pollers for this
# uid, not only the one the PID file names. The PID file is still written and
# honoured, for pollers started by a release that predates the marker.
#
# Pollers from before the marker are plain subshells of start_box.sh, so their
# command line is this script's own: bash running the script file, as in
# `bash box/start_box.sh --no-publish` or `/bin/bash ./start_box.sh`. They are
# swept only by a run that holds the single-instance lock: that lock proves no
# other start_box.sh is running, so another process of that exact shape for
# this uid is a leftover poller. Without the lock that proof is gone, and the
# sweep is skipped.
#
# The shape matters, not just the name. Plenty of live processes name this
# script without running it. The one that bit: the ssh client of the very
# install running this script, `ssh <box> 'cd ~/box && ./start_box.sh'`. When
# the machine running `lager install` or `lager update` is the box itself (a CI
# runner on the bench box, under the same login user), that client is visible
# here, and killing it hung up this script's own session mid-start. A wrapper
# shell such as `bash -c "cd ~/box && ./start_box.sh"` is excluded by shape
# (its first argument is `-c`), and this run's own ancestors are excluded by
# PID as well.
#
# The marker and the script name are overridable only so the unit tests cannot
# touch real processes; production always uses the defaults.
_SSH_SYNC_PID_FILE="${LAGER_SSH_SYNC_PID_FILE:-/tmp/lager-ssh-sync-$(id -u).pid}"
_SSH_SYNC_MARKER="${LAGER_SSH_SYNC_MARKER:-lager-ssh-sync}"
_SSH_SYNC_LEGACY_NAME="${LAGER_SSH_SYNC_LEGACY_NAME:-start_box[.]sh}"
_SSH_SYNC_LEGACY_PATTERN="^([^ ]*/)?bash [^ -][^ ]*${_SSH_SYNC_LEGACY_NAME}( |\$)"
if [ -f "$_SSH_SYNC_PID_FILE" ]; then
    _old_pid=$(cat "$_SSH_SYNC_PID_FILE" 2>/dev/null || true)
    [ -n "$_old_pid" ] && kill "$_old_pid" 2>/dev/null || true
    rm -f "$_SSH_SYNC_PID_FILE" 2>/dev/null \
        || echo "[WARNING] Could not remove $_SSH_SYNC_PID_FILE. Continuing."
fi
if command -v pkill >/dev/null 2>&1; then
    pkill -u "$(id -u)" -f "^${_SSH_SYNC_MARKER}( |\$)" 2>/dev/null || true
    if [ "${_START_LOCK_HELD:-0}" = 1 ]; then
        # pgrep leaves itself out, and this shell and its ancestors are left
        # out by PID. The list goes through a file, not a pipe, so no subshell
        # of this script (whose command line would match) exists while pgrep
        # looks.
        _ancestors=" $$ "
        _a=$$
        while [ -n "$_a" ] && [ "$_a" -gt 1 ] 2>/dev/null; do
            _a=$(ps -o ppid= -p "$_a" 2>/dev/null | tr -d '[:space:]') || _a=""
            [ -n "$_a" ] && _ancestors="$_ancestors$_a "
        done
        _legacy_pids=$(mktemp 2>/dev/null) || _legacy_pids=""
        if [ -n "$_legacy_pids" ]; then
            pgrep -u "$(id -u)" -f "$_SSH_SYNC_LEGACY_PATTERN" > "$_legacy_pids" 2>/dev/null || true
            while read -r _p; do
                case "$_ancestors" in *" $_p "*) continue ;; esac
                echo "  Stopping a key-sync poller left by an earlier run (pid $_p)"
                kill "$_p" 2>/dev/null || true
            done < "$_legacy_pids"
            rm -f "$_legacy_pids"
        fi
    fi
else
    echo "[WARNING] pkill not found; only the poller named in $_SSH_SYNC_PID_FILE was stopped."
fi
# The poller re-executes bash under the marker name, so the sync function and
# the variables it reads must be exported to it.
#
# It also runs in a session of its own. `disown` only drops the job from this
# shell's job table; without setsid the poller keeps this script's process
# group and session. A caller that runs start_box.sh in its own process group
# and later signals that group (to stop the whole tree it started) would stop
# the poller too, and authorized_keys would go unsynced until the next run.
#
# setsid cannot set argv[0], so it execs a bash that does the `exec -a`. Every
# step is an exec, so $! stays the long-lived poller's pid -- provided setsid
# does not fork. It forks only when its caller already leads a process group,
# which this background subshell does only under job control (`set -m` gives
# each job its own group). So job control is off while the poller starts.
#
# Without setsid (macOS, minimal images) the poller starts as before, in this
# script's process group: a missed key sync on a signalled group is better
# than no poller at all.
_SSH_SYNC_LOOP='while true; do sleep 5; _sync_authorized_keys 2>/dev/null; done'
_SSH_SYNC_SETSID=""
command -v setsid >/dev/null 2>&1 && _SSH_SYNC_SETSID=setsid
case $- in *m*) _ssh_sync_monitor=1; set +m ;; *) _ssh_sync_monitor=0 ;; esac
(
    export -f _sync_authorized_keys
    export _AK_BEGIN _AK_END LAGER_AUTHORIZED_KEYS_D
    if [ -n "$_SSH_SYNC_SETSID" ]; then
        exec setsid "$BASH" -c 'exec -a "$0" "$BASH" -c "$1"' \
            "$_SSH_SYNC_MARKER" "$_SSH_SYNC_LOOP"
    fi
    exec -a "$_SSH_SYNC_MARKER" "$BASH" -c "$_SSH_SYNC_LOOP"
) 9>&- > /dev/null 2>&1 &
_SSH_SYNC_PID=$!
if [ "$_ssh_sync_monitor" = 1 ]; then set -m; fi
echo "$_SSH_SYNC_PID" > "$_SSH_SYNC_PID_FILE" 2>/dev/null \
    || echo "[WARNING] Could not write $_SSH_SYNC_PID_FILE. A poller from an earlier run may outlive this one."
# `disown` fails when the job has already exited and been reaped, which is not
# a reason to end the script.
disown "$_SSH_SYNC_PID" 2>/dev/null || true
# --- END ssh-sync pid file ---
echo ""

# Check for JLink directory
# Look for J-Link using the THIRD_PARTY_DIR variable (works for any user)
JL_MOUNT_PYTHON=""

if [ -d "$THIRD_PARTY_DIR" ]; then
    JL_DIR=$(find "$THIRD_PARTY_DIR" -maxdepth 1 -type d -name 'JLink*' 2>/dev/null | head -1)
    if [ -n "$JL_DIR" ] && [ -f "$JL_DIR/JLinkGDBServerCLExe" ]; then
        JL_MOUNT_PYTHON="-v $JL_DIR:/home/www-data/third_party/jlink"
        echo "  J-Link mount: $JL_DIR"
    fi
fi

# Warn if J-Link not found
if [ -z "$JL_MOUNT_PYTHON" ]; then
    echo "  [WARNING] J-Link not found - debug commands will not work"
    echo "    Expected location: $THIRD_PARTY_DIR/JLink_*"
fi
echo ""

# Check for customer binaries directory
CUSTOMER_BINARIES_MOUNT=""
CUSTOMER_BIN_DIR="$THIRD_PARTY_DIR/customer-binaries"

if [ -d "$CUSTOMER_BIN_DIR" ]; then
    CUSTOMER_BINARIES_MOUNT="-v $CUSTOMER_BIN_DIR:/home/www-data/customer-binaries"
    echo "Customer binaries directory found:"
    echo "  Host: $CUSTOMER_BIN_DIR"
    echo "  Container: /home/www-data/customer-binaries"

    # Ensure the well-known subtree used by RAM-resident flash loaders
    # exists (see lager/box/lager/debug/da1469x_loader.py). This lets
    # operators just `scp` a `flash_loader.elf` + `.elf.bin` pair into
    # `~/third_party/customer-binaries/openocd/flash-loaders/<family>/`
    # without first mkdir-ing the chain. Default perms (umask) are fine
    # because the container only reads these files; we don't chmod 777
    # like we do for the customer-binaries root (the container writes
    # uploaded binaries there as www-data, hence the wider perms above).
    # Best-effort — a failure here must not stop the container from
    # starting, since custom binaries / flash-loaders are an optional
    # feature.
    mkdir -p "$CUSTOMER_BIN_DIR/openocd/flash-loaders" 2>/dev/null || true

    # List uploaded binaries (files only — skips subdirectories like the
    # `openocd/` flash-loaders tree ensured above, which is intentionally
    # not a user-uploaded executable). `-L` follows symlinks before the
    # `-type f` test so a symlinked binary (e.g. `ln -s /usr/bin/jq jq`)
    # still surfaces, matching the `os.path.isfile()` filtering used by
    # `_handle_binaries_list` (lager/box/lager/python/service.py) and
    # `lager.binaries.runner.list_binaries`.
    binaries_found=$(find -L "$CUSTOMER_BIN_DIR" -mindepth 1 -maxdepth 1 -type f -printf '%f\n' 2>/dev/null | sort)
    if [ -n "$binaries_found" ]; then
        echo "  Binaries available:"
        echo "$binaries_found" | sed 's/^/    - /'
    else
        echo "  (no uploaded binaries)"
    fi
    echo ""
fi

# Check for oscilloscope daemon (PicoScope support)
#
# No certificate mount: it existed for the WebTransport listeners, which are
# gone. The cert the box generated was self-signed with a ten-year validity,
# and the WebTransport spec caps `serverCertificateHashes` certificates at 14
# days, so no browser would ever have completed that handshake. Control and
# captures both travel over port 9000 now.
OSCILLOSCOPE_MOUNT=""
OSCILLOSCOPE_DAEMON="$THIRD_PARTY_DIR/oscilloscope-daemon"

# Build the daemon from the Rust sources that came with this checkout, if the
# binary sitting there was not built from them.
#
# This lives here rather than in `lager update` because start_box.sh is the
# one path every box goes through: `lager install`, `lager update`, `box
# config apply` and a manual restart all end up running it. Building in
# `lager update` alone meant a freshly provisioned box had no daemon at all,
# so plugging in a PicoScope did nothing until someone thought to run an
# update -- and before that, until someone ran build_daemon.sh and scp'd the
# result over by hand.
#
# Deliberately not conditional on a PicoScope being attached. The point is
# that a scope works the moment it is plugged in, which cannot be true if
# the daemon is only built on boxes that already had one.
#
# The hash lives next to the binary instead of in /etc/lager because this
# directory is owned by the box user unconditionally. /etc/lager is
# bind-mounted into the container and its files can end up owned by
# www-data, and a hash we failed to write would mean rebuilding on every
# single container start.
OSCILLOSCOPE_SRC="${SCRIPT_DIR}/oscilloscope-daemon"
OSCILLOSCOPE_HASH_FILE="$THIRD_PARTY_DIR/oscilloscope-daemon.hash"

# The daemon's build.rs generates its bindings from the headers here, which
# PicoTech's licence keeps out of the repo. It builds each PicoScope family
# whose headers are installed and leaves the others out, so a box with only
# libps2000 gets a daemon for its 2204A.
OSCILLOSCOPE_SDK_INCLUDE="/opt/picoscope/include"

# Keep this digest identical to `_daemon_hash_shell_cmd` in
# cli/commands/utility/update.py, which computes it over SSH to decide
# whether `lager update` may take its "already up to date" early exit. The
# two are pinned together by a test that runs both over one tree and
# compares. `target/` is excluded because it is build output: hashing it
# would mean building changes the hash, so every start would rebuild.
#
# The headers build.rs reads are hashed with the sources: each family's own
# directory, plus libps6000a and libpsospa for the headers families share.
# Otherwise a box that gained a family's SDK would keep the daemon built
# without it until the Rust next changed.
oscilloscope_source_hash() {
    [ -d "$OSCILLOSCOPE_SRC" ] || return 0
    {
        find "$OSCILLOSCOPE_SRC" -type f \
            -not -path '*/target/*' -not -path '*/.git/*' -print0
        for _dir in libps2000 libps2000a libps3000a libps4000a libps5000a \
                libps6000a libpsospa; do
            if [ -d "$OSCILLOSCOPE_SDK_INCLUDE/$_dir" ]; then
                find "$OSCILLOSCOPE_SDK_INCLUDE/$_dir" -type f -print0
            fi
        done
    } | sort -z | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1
}

# Whether build.rs has any family to build. Without one the build can only
# fail, and a failed build records no hash, so every start would try again.
# ps3000a counts only beside a PicoConnectProbes.h: its headers include
# that, and PicoTech ships it with other families. Keep this identical to
# `_daemon_headers_shell_cmd` in cli/commands/utility/update.py, which reads
# the same fact over SSH; a test runs both over the same trees and compares.
picotech_headers_present() {
    for _header in libps2000/ps2000.h libps2000a/ps2000aApi.h \
            libps4000a/ps4000aApi.h libps5000a/ps5000aApi.h; do
        [ -f "$OSCILLOSCOPE_SDK_INCLUDE/$_header" ] && return 0
    done
    [ -f "$OSCILLOSCOPE_SDK_INCLUDE/libps3000a/ps3000aApi.h" ] || return 1
    for _dir in libps3000a libps4000a libps5000a libps6000a libpsospa; do
        [ -f "$OSCILLOSCOPE_SDK_INCLUDE/$_dir/PicoConnectProbes.h" ] && return 0
    done
    return 1
}

# The USB product ids of the attached PicoTech devices (vendor 0ce9), sorted
# and space-separated. sysfs, because the host need not have usbutils. Keep
# identical to `_pico_products_shell_cmd` in cli/commands/utility/update.py;
# a test runs both and compares.
USB_SYSFS_DEVICES="/sys/bus/usb/devices"
picotech_products() {
    for _dev in "$USB_SYSFS_DEVICES"/*; do
        [ "$(cat "$_dev/idVendor" 2>/dev/null)" = 0ce9 ] || continue
        cat "$_dev/idProduct" 2>/dev/null || true
    done | sort -u | tr '\n' ' ' | sed 's/ $//'
}

picotech_device_attached() {
    [ -n "$(picotech_products)" ]
}

# What to install for the attached PicoScopes. Only product ids whose family
# is certain are mapped -- the daemon itself identifies a model by asking the
# driver, not from the id -- and anything else gets the whole set. Keep the
# map and both lists identical to update.py; a test compares them.
PICOTECH_APT_REPO="https://labs.picotech.com/picoscope7/debian/"
PICOTECH_APT_PACKAGES="libps2000 libps2000a libps3000a libps4000a libps5000a libps6000a libpsospa"
picotech_packages_needed() {
    _pkgs=""
    for _pid in $(picotech_products); do
        case "$_pid" in
            1007) _pkgs="$_pkgs libps2000" ;;
            *) echo "$PICOTECH_APT_PACKAGES"; return 0 ;;
        esac
    done
    echo "${_pkgs# }"
}

build_oscilloscope_daemon() {
    # Built in a throwaway container from the `lager` image because that is
    # where the binary runs -- it gets mounted over
    # /usr/local/bin/oscilloscope-daemon below, so the image's glibc is the
    # one it has to match. The host has no Rust toolchain at all.
    #
    # Sources mount read-only: cargo has no reason to write there
    # (`--locked` forbids touching Cargo.lock and build.rs output goes to
    # CARGO_TARGET_DIR), and dirtying the checkout would make `lager
    # update`'s git divergence check disagree with reality.
    #
    # /opt/picoscope keeps its host path because the daemon's build.rs falls
    # back to /opt/picoscope/include for the PicoScope headers, which
    # PicoTech's licence keeps out of the repo.
    #
    # Runs as root: the image's runtime user is www-data, which cannot write
    # to the box user's third_party directory through the mount.
    #
    # The cargo registry and target dir are named volumes, so a rebuild is
    # incremental (seconds) rather than a cold compile (~2 min). They are
    # kept apart from `lager-cargo`, which is mounted at the image's
    # CARGO_HOME and holds box_config's crates installed as www-data -- a
    # root build sharing it would leave files there that www-data cannot
    # write.
    docker run --rm -u 0 \
        -e CARGO_HOME=/daemon-cargo -e CARGO_TARGET_DIR=/daemon-target \
        -v lager-daemon-cargo:/daemon-cargo \
        -v lager-daemon-target:/daemon-target \
        -v "$OSCILLOSCOPE_SRC:/src:ro" \
        -v /opt/picoscope:/opt/picoscope:ro \
        -v "$THIRD_PARTY_DIR:/out" \
        lager sh -c 'cd /src && cargo build --release --locked --package daemon && install -m 0755 /daemon-target/release/daemon /out/.oscilloscope-daemon.new'
}

if [ -d "$OSCILLOSCOPE_SRC" ] && docker image inspect lager >/dev/null 2>&1; then
    mkdir -p "$THIRD_PARTY_DIR"
    # `|| true` on both: this script runs under `set -e`, where a non-zero
    # exit from a command substitution aborts it. Failing to work out
    # whether the daemon is current must not stop the box from starting.
    _osc_new_hash="$(oscilloscope_source_hash || true)"
    _osc_old_hash="$(cat "$OSCILLOSCOPE_HASH_FILE" 2>/dev/null || true)"

    _osc_stale=""
    if [ ! -f "$OSCILLOSCOPE_DAEMON" ] || [ -z "$_osc_old_hash" ] \
       || [ "$_osc_old_hash" != "$_osc_new_hash" ]; then
        _osc_stale=1
    fi

    # Built with or without the PicoTech headers: without them it drives
    # Rigol scopes only. Loud only with a PicoScope attached, since a box
    # with none never needs the SDK. The headers are part of the source
    # hash, so installing them later rebuilds with PicoScope support.
    if [ -n "$_osc_stale" ] && ! picotech_headers_present && picotech_device_attached; then
        _osc_pkgs="$(picotech_packages_needed)"
        echo "WARNING: a PicoScope is attached but the oscilloscope daemon cannot drive it:"
        echo "         no PicoTech SDK headers in $OSCILLOSCOPE_SDK_INCLUDE."
        echo "         Install $_osc_pkgs from $PICOTECH_APT_REPO"
        echo "         ('sudo apt-get install $_osc_pkgs' once that repo is added, or rerun"
        echo "         'lager install' with --version set to this box's version, which adds"
        echo "         it). The next start rebuilds the daemon with PicoScope support."
    fi
    if [ -n "$_osc_stale" ]; then
        if [ -f "$OSCILLOSCOPE_DAEMON" ]; then
            echo "Oscilloscope daemon is out of date; rebuilding..."
        else
            echo "Oscilloscope daemon not built yet; building..."
        fi
        echo "  (first build takes a few minutes; later ones are incremental)"

        if build_oscilloscope_daemon; then
            # Rename rather than write in place. The old binary may still be
            # mounted into the running container this script is about to
            # replace; a rename swaps the directory entry and leaves that
            # container on its old inode, where writing through the mount
            # would fail with ETXTBSY. It also means a build that dies
            # midway cannot leave a truncated binary behind, which the
            # existence check below would happily mount.
            if mv -f "$THIRD_PARTY_DIR/.oscilloscope-daemon.new" "$OSCILLOSCOPE_DAEMON"; then
                printf '%s\n' "$_osc_new_hash" > "$OSCILLOSCOPE_HASH_FILE" 2>/dev/null || true
                echo "[OK] Oscilloscope daemon built"
            fi
        else
            # Never fatal. The daemon drives the scopes and nothing else, so
            # a box that cannot compile it must still come up with
            # everything else working. No hash is recorded, so the next run
            # retries instead of assuming this one succeeded.
            rm -f "$THIRD_PARTY_DIR/.oscilloscope-daemon.new"
            echo "WARNING: the oscilloscope daemon failed to build."
            echo "         Everything else starts normally; scope support"
            echo "         will use the previous daemon, if any."
        fi
    fi
fi

if [ -f "$OSCILLOSCOPE_DAEMON" ]; then
    OSCILLOSCOPE_MOUNT="-v $OSCILLOSCOPE_DAEMON:/usr/local/bin/oscilloscope-daemon:ro"
    echo "Oscilloscope daemon found:"
    echo "  Host: $OSCILLOSCOPE_DAEMON"
    echo "  Container: /usr/local/bin/oscilloscope-daemon"
    echo ""
else
    echo "Oscilloscope daemon not found (scope support disabled)"
    echo "  Expected: $OSCILLOSCOPE_DAEMON"
    echo "  Built on start from box/oscilloscope-daemon/; see above for why it was not."
    echo ""
fi

# Lager Box config (declarative). Optional. No-op when /etc/lager/box_config.json is absent.
# A malformed config is logged but never blocks the container start; the box always comes up.
#
# render_docker_args.py writes a bash-sourceable file declaring three arrays
# (BOX_CONFIG_MOUNTS, BOX_CONFIG_ENV, BOX_CONFIG_HOST_PATHS). Sourcing + array
# expansion preserves values containing whitespace / $ / quotes through to
# docker run — the previous stdout-and-unquoted-expansion path mangled them.
BOX_CONFIG_FILE="/etc/lager/box_config.json"
BOX_CONFIG_ARGS_FILE="/etc/lager/box_config.docker.sh"
PIP_REQS_FILE="/etc/lager/user_requirements.txt"
CARGO_PKGS_FILE="/etc/lager/cargo_packages.txt"
# CARGO_HOME inside the container, set by box.Dockerfile and backed by the
# lager-cargo volume. `cargo install` writes here, NOT to $HOME/.cargo --
# /home/www-data/.cargo does not exist on the box.
CARGO_HOME_IN_CONTAINER="/opt/rust/cargo"
NPM_PKGS_FILE="/etc/lager/npm_packages.txt"
BOX_CONFIG_MOUNTS=()
BOX_CONFIG_ENV=()
BOX_CONFIG_HOST_PATHS=()
# Scalar, not an array. Overwritten by the render below when a config declares
# it; the default stands for a box with no /etc/lager/box_config.json, an
# unreadable one, or a lager predating the setting.
BOX_CONFIG_NETWORK=lagernet
# The configured mode when the render withheld it, else empty. A switch to host
# networking happens only through `lager box-config apply`, which runs this
# script with LAGER_APPLY_NETWORK_SWITCH=1 after checking the box stays
# reachable; every other start keeps the mode the last apply recorded.
BOX_CONFIG_NETWORK_PENDING=
# Set by any renderer that fails below. The container still comes up (that is a
# hard requirement of this script), but the script exits 3 at the end so the
# caller can tell "box is up AND config applied" from "box is up but the config
# did NOT apply". See the exit at the bottom of this file.
BOX_CONFIG_RENDER_FAILED=0
if [ -f "$BOX_CONFIG_FILE" ]; then
    echo "Lager Box config detected at $BOX_CONFIG_FILE"
    if ! python3 "${SCRIPT_DIR}/lager/box_config/render_docker_args.py" \
            "$BOX_CONFIG_FILE" "$BOX_CONFIG_ARGS_FILE"; then
        echo "[ERROR] Could not render docker args from box_config.json (see above);"
        echo "        the container will start from the PREVIOUS render if one exists"
        echo "        (stale mounts/volumes/env), or with none at all if it does not."
        BOX_CONFIG_RENDER_FAILED=1
    fi
    # Source whether the renderer succeeded or not — on failure it still
    # writes empty arrays, which is the right "no box-config" state. Skipping
    # the source on failure would leave stale arrays from any earlier run in
    # the same shell.
    if [ -f "$BOX_CONFIG_ARGS_FILE" ]; then
        # shellcheck disable=SC1090
        source "$BOX_CONFIG_ARGS_FILE"
    fi
    if [ ${#BOX_CONFIG_MOUNTS[@]} -gt 0 ]; then
        echo "  Mount/volume args (${#BOX_CONFIG_MOUNTS[@]}): ${BOX_CONFIG_MOUNTS[*]}"
    fi
    if [ ${#BOX_CONFIG_ENV[@]} -gt 0 ]; then
        echo "  Env args (${#BOX_CONFIG_ENV[@]}): ${BOX_CONFIG_ENV[*]}"
    fi
    # Pre-create bind-mount host paths so `docker run` doesn't fail when a
    # path is declared in box_config.json but doesn't exist yet on the host.
    # We can only mkdir as the current user (lagerdata); root-owned parents
    # like /srv still need a one-time `sudo mkdir + chown 33:33` from the
    # operator. Failures here are warnings, never fatal. `-e`, not `-d`: a
    # mount of an existing FILE (/usr/bin/lsusb, /usr/bin/dfu-util) is already
    # there, and `-d` sent it down the mkdir path to a false warning.
    for _p in "${BOX_CONFIG_HOST_PATHS[@]}"; do
        if [ ! -e "$_p" ]; then
            if mkdir -p "$_p" 2>/dev/null; then
                echo "  Created host path $_p"
            else
                echo "  [WARNING] Could not create $_p (try: sudo mkdir -p $_p && sudo chown 33:33 $_p)"
            fi
        fi
    done
    unset _p

    # Render pip_packages from box_config.json into the requirements file that
    # the in-container `pip install -r` step (below) reads. A render failure is
    # NOT fatal to the container — it always comes up — but it is fatal to the
    # apply: the install steps below key off these files, so a failed render
    # means the box silently runs the previous package set (or none at all).
    # BOX_CONFIG_RENDER_FAILED makes the script exit non-zero at the end so
    # `lager box config apply` reports failure instead of stamping the
    # applied-hash on a config it never actually applied.
    if ! python3 "${SCRIPT_DIR}/lager/box_config/render_pip_requirements.py" \
            "$BOX_CONFIG_FILE" "$PIP_REQS_FILE" 2>&1; then
        echo "[ERROR] Failed to render pip_packages; using existing $PIP_REQS_FILE."
        BOX_CONFIG_RENDER_FAILED=1
    fi

    # Same idea for cargo_packages: render to a flat file the post-run loop
    # below reads, one crate spec per non-comment line.
    if ! python3 "${SCRIPT_DIR}/lager/box_config/render_cargo_packages.py" \
            "$BOX_CONFIG_FILE" "$CARGO_PKGS_FILE" 2>&1; then
        echo "[ERROR] Failed to render cargo_packages; using existing $CARGO_PKGS_FILE."
        BOX_CONFIG_RENDER_FAILED=1
    fi

    # Same for npm_packages — flat file the post-run loop reads. Container must
    # ship npm in its image (or have nodejs+npm in apt_packages); a missing
    # `npm` binary fails the install loop with a clear error.
    if ! python3 "${SCRIPT_DIR}/lager/box_config/render_npm_packages.py" \
            "$BOX_CONFIG_FILE" "$NPM_PKGS_FILE" 2>&1; then
        echo "[ERROR] Failed to render npm_packages; using existing $NPM_PKGS_FILE."
        BOX_CONFIG_RENDER_FAILED=1
    fi
    echo ""
fi

# Get environment variables that will be passed to Python scripts
[[ -f "$HOME/.env" ]] && source "$HOME/.env" || true

# Auto-detect Docker interface
DOCKER_IFACE=$(ip -4 addr show docker0 2>/dev/null | grep 'inet ' | awk '{print $2}' | cut -d'/' -f1)
if [ -z "$DOCKER_IFACE" ]; then
    DOCKER_IFACE=$(/sbin/ifconfig docker0 2>/dev/null | grep -Po 'inet\W+\K\d+\.\d+\.\d+\.\d+' || echo "172.17.0.1")
fi

# Auto-detect Tailscale/VPN interface for logging
VPN_INFO=""
if command -v tailscale &> /dev/null; then
    VPN_IP=$(tailscale ip -4 2>/dev/null || echo "")
    if [ -n "$VPN_IP" ]; then
        VPN_INFO="Tailscale: $VPN_IP"
    fi
fi

# --- BEGIN network mode (extracted verbatim by test/unit/box/test_network_mode.py) ---
# Docker network for the container, from box_config.json via
# render_docker_args.py. "host" exists so AF_BLUETOOTH/hci0 is reachable inside
# the container: the kernel registers that address family only in the initial
# network namespace, so raw HCI tooling cannot see the adapter on lagernet.
# bleak is unaffected either way -- it reaches the host's bluetoothd over the
# mounted /var/run/dbus socket rather than through a BT socket of its own.
#
# An unknown value is corrected to the default rather than passed through. The
# renderer validates against the same allowlist, so a bad value only reaches
# here from a hand-edited box_config.docker.sh -- and an unknown --network makes
# `docker run` fail outright, which would take the whole box down to punish a
# typo.
case "$BOX_CONFIG_NETWORK" in
    lagernet|host) ;;
    *)
        echo "[WARNING] Unknown network mode '$BOX_CONFIG_NETWORK'; falling back to lagernet"
        BOX_CONFIG_NETWORK=lagernet
        ;;
esac
# The render already chose the network. This only says why it differs from the
# config, so an operator who set host and then ran an update is not left
# guessing.
if [ -n "$BOX_CONFIG_NETWORK_PENDING" ]; then
    echo "[WARNING] Network mode '$BOX_CONFIG_NETWORK_PENDING' is configured but not applied;"
    echo "          staying on '$BOX_CONFIG_NETWORK'. Run 'lager box-config apply' to switch."
fi
# --- END network mode ---

echo "Network configuration:"
echo "  Docker Interface: $DOCKER_IFACE"
echo "  Container network: $BOX_CONFIG_NETWORK"
if [ -n "$VPN_INFO" ]; then
    echo "  VPN: $VPN_INFO"
fi
echo ""

# Start the Lager container. The ports below are what the container listens
# on; whether they are published on the host is decided by PORT_PUBLISH_ARGS
# further down, which is empty under --no-publish.
# Port 5000: Python Execution Service (replaces controller)
# Port 8100: MCP Server (AI agent integration)
# Port 8765: Debug Service
# Port 9000: UART HTTP+WebSocket Server
# Port 8081-8090: Remote debugging (PDB, etc.)
# Port 2331-2342: GDB / SWO / Telnet ports for the GDB-side window (3 ports
#   per slot × 4 slots). Slot N gets GDB=2331+3N, SWO=2332+3N, Telnet=2333+3N.
#   This window is shared between the J-Link and OpenOCD backends — the
#   server type bound to a port is determined by which probe occupies that
#   slot. The 3-port stride is required because JLinkGDBServer's hardcoded
#   SWO/Telnet defaults (2332/2333) collide with adjacent slots if the
#   stride is 1; OpenOCD just leaves SWO/Telnet unused.
# Port 4444-4447: OpenOCD interactive telnet (one port per slot, slot N=4444+N).
# Port 6666-6669: OpenOCD TCL/RPC (one port per slot, slot N=6666+N). The
#   lager debug service dispatches all OpenOCD runtime commands (flash/erase/
#   reset/memrd/RTT) through these ports.
# Port 9090-9097: RTT telnet (two channels per probe slot; up to 4 probes × 2
#   channels). Both J-Link (RTTTelnetPort) and OpenOCD (rtt server start)
#   bind to this range — slot N's RTT base is 9090+2N.
# NOTE: the hard-coded -v list below is reproduced as RESERVED_CONTAINER_PATHS
# in box/lager/box_config/config.py so that `lager box config mount add`
# rejects user mounts that would collide. If you add or rename anything here,
# update the constant too — otherwise users can write a config that validates
# but blows up at `docker run` mid-bounce with "Duplicate mount point".
#
# The two `lager-cargo` / `lager-npm-global` named volumes persist
# user-installed cargo crates and global npm packages across container
# recreation. Without them, every `lager update` (or `box config apply`)
# rebuilds the container from scratch and the post-run loops below recompile
# `cargo install` packages from source — minutes per update. With them, the
# second-and-onward run sees "already installed" and finishes in seconds.
# `lager update` wipes both volumes alongside `docker rmi lager` whenever
# the build-hash (Dockerfile + requirements.txt) changes, so a Dockerfile
# rustup/node bump can't leave a stale toolchain in the volume.
#
# The container's mount convention puts user files at /home/www-data/... (see
# the -v lines below and BOX_CONFIG_MOUNTS). Override HOME so ~-aware tools
# (cargo's env file, ssh's default config, pip user installs, etc.) find them.
# Without this, $HOME defaults to /var/www per /etc/passwd and ~-expansion
# misses everything.

# Instrument device access: udev_rules/99-instrument.rules sets instrument
# device nodes to MODE 0660, GROUP "lager" on the host. The container runs as
# www-data, so it needs the host group's GID as a supplementary group to open
# the devices. Resolved numerically because the GID mapping is what matters
# inside the container, not the group name.
LAGER_GROUP_ADD=()
LAGER_GID="$(getent group lager | cut -d: -f3)"
if [ -n "$LAGER_GID" ]; then
    LAGER_GROUP_ADD=(--group-add "$LAGER_GID")
else
    echo "[WARNING] Host group 'lager' not found. Instrument udev rules grant"
    echo "          access via GROUP=\"lager\"; without it the container cannot"
    echo "          open instrument USB devices. Create it with:"
    echo "              sudo groupadd lager && sudo udevadm trigger"
fi

# LAGER_DISABLE_UART_SERVICE and LAGER_MCP_NO_PUBLISH reach the container
# through BOX_CONFIG_ENV (sourced above). Both are read here with the same
# truthiness rule as start-services.sh.
#
# LAGER_DISABLE_UART_SERVICE: start-services.sh already declines to launch
# box_http_server.py when it is truthy. That alone does not free port 9000:
# docker-proxy binds a published port whether or not anything listens behind
# it, so the host port stayed occupied and the flag did not deliver the one
# thing it exists for. Decline to publish the port too.
#
# LAGER_MCP_NO_PUBLISH: the MCP server keeps running inside the container, but
# port 8100 is not published on the host. The server performs no
# authentication, and --no-publish would take every other port with it.
# --- BEGIN service publish opt-outs (run by test/unit/box/test_mcp_publish_opt_out.py) ---
UART_SERVICE_DISABLED=0
MCP_PUBLISH_DISABLED=0
for _env_arg in "${BOX_CONFIG_ENV[@]}"; do
    case "$_env_arg" in
        LAGER_DISABLE_UART_SERVICE=*)
            case "$(echo "${_env_arg#LAGER_DISABLE_UART_SERVICE=}" | tr '[:upper:]' '[:lower:]')" in
                1|true|yes) UART_SERVICE_DISABLED=1 ;;
            esac
            ;;
        LAGER_MCP_NO_PUBLISH=*)
            case "$(echo "${_env_arg#LAGER_MCP_NO_PUBLISH=}" | tr '[:upper:]' '[:lower:]')" in
                1|true|yes) MCP_PUBLISH_DISABLED=1 ;;
            esac
            ;;
    esac
done
unset _env_arg
# --- END service publish opt-outs ---

# Host port publishing. Empty under --no-publish: lagernet-only, a reverse
# proxy on the same network owns the host ports.
# --- BEGIN port publishing (extracted verbatim by test/unit/box/test_firewall_port_allowlist.py) ---
PORT_PUBLISH_ARGS=()
if [ -z "$NO_PUBLISH" ] && [ "$BOX_CONFIG_NETWORK" != "host" ]; then
    PORT_PUBLISH_ARGS=(
        -p 5000:5000
        -p 8301:5000
        -p 8080:8080
        -p 8081-8090:8081-8090
        -p 8765:8765
        -p 2331-2342:2331-2342
        -p 4444-4447:4444-4447
        -p 6666-6669:6666-6669
        -p 9090-9097:9090-9097
    )
    if [ "$MCP_PUBLISH_DISABLED" = "1" ]; then
        echo "Not publishing port 8100 (LAGER_MCP_NO_PUBLISH set; the MCP server runs inside the container only)"
    else
        PORT_PUBLISH_ARGS+=(-p 8100:8100)
    fi
    if [ "$UART_SERVICE_DISABLED" = "1" ]; then
        echo "Not publishing port 9000 (LAGER_DISABLE_UART_SERVICE set; port left free on the host)"
    else
        PORT_PUBLISH_ARGS+=(-p 9000:9000)
    fi
elif [ "$BOX_CONFIG_NETWORK" = "host" ]; then
    echo "Port publishing skipped (network mode 'host'): the container binds host ports directly"
    if [ "$MCP_PUBLISH_DISABLED" = "1" ]; then
        echo "[WARNING] LAGER_MCP_NO_PUBLISH has no effect in network mode 'host': the MCP server listens on host port 8100 directly"
    fi
else
    echo "Port publishing disabled (--no-publish): container reachable via lagernet only"
fi
# --- END port publishing ---

# Checked before the running container is stopped, so a conflict leaves it
# serving. Docker would otherwise refuse the new container mid-swap and the
# box would be left with none.
# --- BEGIN port preflight (extracted verbatim by test/unit/box/test_gateway_coresidence.py) ---
_publish_ports() {
    for _pp_spec in "$@"; do
        [ "$_pp_spec" = "-p" ] && continue
        _pp_range=${_pp_spec%%:*}
        _pp_p=${_pp_range%-*}
        _pp_hi=${_pp_range#*-}
        while [ "$_pp_p" -le "$_pp_hi" ]; do
            echo "$_pp_p"
            _pp_p=$((_pp_p + 1))
        done
    done
}
if [ "${#PORT_PUBLISH_ARGS[@]}" -gt 0 ]; then
    _pp_conflicts=$(_port_conflicts $(_publish_ports "${PORT_PUBLISH_ARGS[@]}"))
    if [ -n "$_pp_conflicts" ]; then
        _report_port_conflicts "$_pp_conflicts"
        exit 5
    fi
fi
if [ -n "$EXPLICIT_PUBLISH" ]; then
    rm -f "$NO_PUBLISH_MARKER" 2>/dev/null || true
fi
# --- END port preflight ---

# Cap the container's memory below the host's. Uncapped, one leaking process
# in the container starves the whole host: on 2026-10-24 the scope daemon
# reached 15 GB, snapd and journald hit their watchdogs, systemd-networkd timed
# out and gave up on the Wi-Fi, and the box stayed off the network until it
# was power-cycled. With a cap the kernel kills inside the container and the
# host stays reachable. The cap is three quarters of RAM, leaving the host at
# least 1 GiB; LAGER_CONTAINER_MEMORY_MB overrides it, and 0 removes it.
# --- BEGIN container memory limit (extracted verbatim by test/unit/box/test_container_memory_limit.py) ---
_container_memory_mb() {
    if [ -n "${LAGER_CONTAINER_MEMORY_MB:-}" ]; then
        echo "$LAGER_CONTAINER_MEMORY_MB"
        return
    fi
    _cmm_total=$(awk '/^MemTotal:/ { print int($2 / 1024) }' "${1:-/proc/meminfo}" 2>/dev/null)
    case "$_cmm_total" in ''|*[!0-9]*) echo 0; return ;; esac
    _cmm_cap=$(( _cmm_total * 3 / 4 ))
    if [ $(( _cmm_total - _cmm_cap )) -lt 1024 ]; then
        _cmm_cap=$(( _cmm_total - 1024 ))
    fi
    # Too small a host to leave 1 GiB and still run the container: no cap.
    [ "$_cmm_cap" -ge 1024 ] || _cmm_cap=0
    echo "$_cmm_cap"
}
LAGER_MEMORY_ARGS=()
_LAGER_MEMORY_MB=$(_container_memory_mb)
if [ "$_LAGER_MEMORY_MB" -gt 0 ] 2>/dev/null; then
    # --memory-swap equal to --memory: no swap on top, so a leak is killed
    # instead of dragging the host through swap first.
    LAGER_MEMORY_ARGS=(--memory "${_LAGER_MEMORY_MB}m" --memory-swap "${_LAGER_MEMORY_MB}m")
fi
# --- END container memory limit ---

# Stop existing container if running
if docker ps -a --format '{{.Names}}' | grep -q '^lager$'; then
    echo "Stopping existing lager container..."
    docker stop lager 2>/dev/null || true
    docker rm lager 2>/dev/null || true
fi

# A docker run that fails leaves a lager container in the Created state, and
# its stderr names the cause in Docker's words only. Say which port and which
# container, and remove the leftover.
# --- BEGIN docker run failure (extracted verbatim by test/unit/box/test_gateway_coresidence.py) ---
_report_run_failure() {
    docker rm -f lager >/dev/null 2>&1 || true
    if grep -qiE 'port is already allocated|address already in use' "$1"; then
        _rrf_port=$(sed -nE 's/.*(Bind for|listen tcp[46]?) [^ ]*:([0-9]+)[: ].*/\2/p' "$1" | head -n 1)
        _rrf_holder=$(_holder_of "$_rrf_port" "$(_host_port_holders)")
        echo ""
        if [ -n "$_rrf_holder" ]; then
            echo "ERROR: the lager container could not start: host port ${_rrf_port} is held by container '${_rrf_holder}'."
        else
            echo "ERROR: the lager container could not start: host port ${_rrf_port:-?} is in use by a process outside Docker."
            echo "  Find it with: sudo ss -ltnp 'sport = :${_rrf_port}'"
        fi
        echo "  The half-created lager container was removed. Free the port, or start"
        echo "  lager with --no-publish if a gateway on lagernet forwards to it."
        return 5
    fi
    echo ""
    echo "ERROR: docker run failed (exit $2). The half-created lager container was removed."
    return "$2"
}
# --- END docker run failure ---

_RUN_ERR=$(mktemp)
_run_rc=0
docker run -d \
    --network "$BOX_CONFIG_NETWORK" \
    --privileged \
    "${LAGER_GROUP_ADD[@]}" \
    "${LAGER_MEMORY_ARGS[@]}" \
    -v /tmp:/tmp \
    -v /dev:/dev \
    -v /sys/bus/usb:/sys/bus/usb:ro \
    -v /sys/devices:/sys/devices:ro \
    -v /var/run/dbus:/var/run/dbus \
    -v /etc/lager:/etc/lager \
    -v /home/lagerdata/.ssh:/home/www-data/.ssh \
    -v /etc/hostname:/host/etc/hostname:ro \
    -v /etc/os-release:/host/etc/os-release:ro \
    -v /opt/SEGGER:/opt/SEGGER:ro \
    -v /opt/picoscope/lib:/opt/picoscope/lib:ro \
    -v lager-cargo:/opt/rust/cargo \
    -v lager-npm-global:/home/www-data/.npm-global \
    ${JL_MOUNT_PYTHON} \
    ${CUSTOMER_BINARIES_MOUNT} \
    ${OSCILLOSCOPE_MOUNT} \
    "${BOX_CONFIG_MOUNTS[@]}" \
    "${BOX_CONFIG_ENV[@]}" \
    "${PORT_PUBLISH_ARGS[@]}" \
    --env "LAGER_HOST=$DOCKER_IFACE" \
    --env "PYTHONBREAKPOINT=lager.breakpoint.pause" \
    -e HOME=/home/www-data \
    --log-driver json-file \
    --log-opt max-size=10m \
    --log-opt max-file=3 \
    --name lager \
    --restart always \
    lager 2>"$_RUN_ERR" || _run_rc=$?
cat "$_RUN_ERR" >&2
if [ "$_run_rc" -ne 0 ]; then
    _report_run_failure "$_RUN_ERR" "$_run_rc" || _run_rc=$?
    rm -f "$_RUN_ERR"
    exit "$_run_rc"
fi
rm -f "$_RUN_ERR"

echo "Lager Box container started"
echo ""

# --- BEGIN image cleanup (extracted verbatim by test/unit/box/test_image_cleanup.py) ---
# Reclaim the disk an image change leaves behind. Building or pulling a new
# `lager` image moves the tag off the one the box ran before; that image is
# left untagged and used by no container, ~5 GB each. Some callers prune
# afterwards and some never did, and boxes updated by the latter were found
# carrying a dozen and more of them, until the disk filled. Doing it here, once the new container is up, covers every
# caller. A failed `docker run` exits above, so its fallback image survives.
#
#  - `image prune -f` removes DANGLING images only. Never `-a`: that would also
#    delete the layers backing the current `lager` image.
#  - The build cache is deliberately left alone: it is what makes the next
#    update take about a minute instead of 10-20. On Docker 29 / BuildKit 0.26,
#    `builder prune --filter until=...` removed nothing and `--keep-storage`
#    removed the newest build's cache first, so no prune here can keep "what
#    the last build used". Clearing it is a separate, deliberate step
#    (`docker builder prune -af`) for a disk that is actually full.
#  - The `lagerdata/*` images belong to the multi-container runtime the single
#    `lager` container replaced. They are still tagged, so no prune reaches
#    them. `rmi` without -f refuses an image a container still uses.
#
# Best effort throughout: the box is up, and nothing here may change that.
cleanup_replaced_images() {
    local t=""
    command -v timeout >/dev/null 2>&1 && t="timeout 300"
    echo "Removing replaced images..."
    $t docker image prune -f >/dev/null 2>&1 || true
    $t docker rmi lagerdata/controller >/dev/null 2>&1 || true
    $t docker rmi lagerdata/gatewaypy3 >/dev/null 2>&1 || true
    $t docker rmi lagerdata/rtc >/dev/null 2>&1 || true
}
cleanup_replaced_images
# --- END image cleanup ---

# Install user-requested pip packages from box_config.json into the running
# container. The renderer above already wrote /etc/lager/user_requirements.txt
# from BoxConfig.pip_packages; here we apply it. Skipped when the file has no
# non-comment content. A failure here exits the script non-zero so
# `lager box config apply` can detect it and skip updating applied-hash.
#
# Timeouts: pip is bounded at PIP_INSTALL_TIMEOUT seconds so a stuck dep
# resolver or wedged download can't run past the SSH ceiling in
# _bounce_container (~900s) and split-brain with the CLI's rollback path.
PIP_INSTALL_TIMEOUT="${LAGER_PIP_INSTALL_TIMEOUT:-300}"
CARGO_INSTALL_TIMEOUT="${LAGER_CARGO_INSTALL_TIMEOUT:-180}"
NPM_INSTALL_TIMEOUT="${LAGER_NPM_INSTALL_TIMEOUT:-180}"
if [ -s "$PIP_REQS_FILE" ] && grep -qvE '^[[:space:]]*(#|$)' "$PIP_REQS_FILE"; then
    echo "Installing user pip packages into container (timeout: ${PIP_INSTALL_TIMEOUT}s)..."
    # Wait briefly for the container's services to be ready enough to exec.
    for _ in 1 2 3 4 5; do
        docker exec lager true 2>/dev/null && break
        sleep 1
    done
    # if/else (not `if ! ...`) so $? inside the else branch is the actual
    # exit code of the timeout/docker-exec — `!` inverts the exit status
    # and `$?` after `!cmd` is always 0 or 1, not the underlying rc.
    if timeout "$PIP_INSTALL_TIMEOUT" docker exec lager pip3 install -r "$PIP_REQS_FILE"; then
        :
    else
        _rc=$?
        if [ "$_rc" -eq 124 ]; then
            echo "[ERROR] User pip install timed out after ${PIP_INSTALL_TIMEOUT}s; container is up but pip_packages may be incomplete."
        else
            echo "[ERROR] User pip install failed (rc=$_rc); container is up but pip_packages may be incomplete."
        fi
        unset _rc
        # Exit 3, not 1: the container is UP (these installs run after `docker run`),
        # the config just didn't fully apply. `lager box config apply` must not roll
        # back a healthy container, and must not stamp the applied-hash.
        exit 3
    fi
    echo "Installed/verified user pip package(s) into the container."
    echo ""
else
    if [ ! -f "$PIP_REQS_FILE" ]; then
        echo "No pip packages to install ($PIP_REQS_FILE absent)."
    else
        echo "No pip packages to install ($PIP_REQS_FILE lists none)."
    fi
fi

# Install user-requested cargo crates from box_config.json into the running
# container. Cargo install is idempotent (skips already-installed at the same
# version with a warning, no error), so always running this is safe.
#
# Per-crate timeout (vs. one timeout for the whole loop) so a single
# slow-compiling crate doesn't budget-starve the others, and so the user
# gets a precise error pointing at the culprit.
if [ -s "$CARGO_PKGS_FILE" ] && grep -qvE '^[[:space:]]*(#|$)' "$CARGO_PKGS_FILE"; then
    echo "Installing user cargo crates into container (per-crate timeout: ${CARGO_INSTALL_TIMEOUT}s)..."
    for _ in 1 2 3 4 5; do
        docker exec lager true 2>/dev/null && break
        sleep 1
    done
    _cargo_failed=0
    while IFS= read -r _crate_spec; do
        # Skip blanks and comments.
        case "$_crate_spec" in
            ''|\#*) continue ;;
        esac
        # Translate `name@version` to `name --version version` for cargo
        # install. Bare `name` passes through unchanged.
        if [[ "$_crate_spec" == *"@"* ]]; then
            _name="${_crate_spec%@*}"
            _ver="${_crate_spec#*@}"
            _args=("$_name" "--version" "$_ver")
        else
            _args=("$_crate_spec")
        fi
        # `bash -c` (not `bash -lc`): a login shell re-sources /etc/profile
        # which resets PATH and drops /opt/rust/cargo/bin from the Dockerfile's
        # ENV PATH, making `cargo` unfindable. Non-login `-c` inherits docker
        # ENV cleanly.
        if timeout "$CARGO_INSTALL_TIMEOUT" docker exec lager bash -c "cargo install ${_args[*]}"; then
            :
        else
            _rc=$?
            if [ "$_rc" -eq 124 ]; then
                echo "[ERROR] cargo install timed out after ${CARGO_INSTALL_TIMEOUT}s for: $_crate_spec"
            else
                echo "[ERROR] cargo install failed (rc=$_rc) for: $_crate_spec"
            fi
            _cargo_failed=1
        fi
    done < "$CARGO_PKGS_FILE"
    unset _crate_spec _name _ver _args _rc
    if [ "$_cargo_failed" -ne 0 ]; then
        echo "[ERROR] One or more cargo crates failed to install; container is up but cargo_packages may be incomplete."
        # Exit 3, not 1: the container is UP (these installs run after `docker run`),
        # the config just didn't fully apply. `lager box config apply` must not roll
        # back a healthy container, and must not stamp the applied-hash.
        exit 3
    fi
    echo "Installed/verified cargo crate(s) into $CARGO_HOME_IN_CONTAINER/bin."
    echo ""
else
    # Say so. A skip here is indistinguishable from a success at the apply
    # layer, because `lager box config apply` discards this transcript unless
    # the run exits 3 -- so a config that never rendered a crate and a config
    # whose crates all installed both print nothing at all.
    if [ ! -f "$CARGO_PKGS_FILE" ]; then
        echo "No cargo crates to install ($CARGO_PKGS_FILE absent)."
    else
        echo "No cargo crates to install ($CARGO_PKGS_FILE lists none)."
    fi
fi

# Install user-requested npm packages globally inside the container. `npm
# install -g <spec>` accepts both `name` and `name@version` directly (no
# arg splitting needed). Per-package timeout mirrors the cargo loop so one
# slow registry response can't dominate the SSH budget.
if [ -s "$NPM_PKGS_FILE" ] && grep -qvE '^[[:space:]]*(#|$)' "$NPM_PKGS_FILE"; then
    echo "Installing user npm packages into container (per-package timeout: ${NPM_INSTALL_TIMEOUT}s)..."
    for _ in 1 2 3 4 5; do
        docker exec lager true 2>/dev/null && break
        sleep 1
    done
    _npm_failed=0
    while IFS= read -r _npm_spec; do
        case "$_npm_spec" in
            ''|\#*) continue ;;
        esac
        # See cargo loop above for why `bash -c` (not `bash -lc`).
        if timeout "$NPM_INSTALL_TIMEOUT" docker exec lager bash -c "npm install -g $_npm_spec"; then
            :
        else
            _rc=$?
            if [ "$_rc" -eq 124 ]; then
                echo "[ERROR] npm install timed out after ${NPM_INSTALL_TIMEOUT}s for: $_npm_spec"
            else
                echo "[ERROR] npm install failed (rc=$_rc) for: $_npm_spec"
            fi
            _npm_failed=1
        fi
    done < "$NPM_PKGS_FILE"
    unset _npm_spec _rc
    if [ "$_npm_failed" -ne 0 ]; then
        echo "[ERROR] One or more npm packages failed to install; container is up but npm_packages may be incomplete."
        # Exit 3, not 1: the container is UP (these installs run after `docker run`),
        # the config just didn't fully apply. `lager box config apply` must not roll
        # back a healthy container, and must not stamp the applied-hash.
        exit 3
    fi
    echo "Installed/verified user npm package(s) into the container."
    echo ""
else
    if [ ! -f "$NPM_PKGS_FILE" ]; then
        echo "No npm packages to install ($NPM_PKGS_FILE absent)."
    else
        echo "No npm packages to install ($NPM_PKGS_FILE lists none)."
    fi
fi

echo "========================================"
echo "Box started successfully!"
echo "========================================"
echo ""
# Under --no-publish these are container ports on lagernet, not host ports, so
# every "<box-ip>:<port>" instruction below is wrong for that box. Say which it
# is rather than printing the published form unconditionally.
if [ -n "$NO_PUBLISH" ]; then
    echo "Services running (lagernet only -- ports are NOT published on the host):"
    echo "  Reach them at the container's lagernet address, or through the reverse"
    echo "  proxy that owns the host ports. <box-ip>:<port> will not connect."
else
    echo "Services running:"
fi
echo "  - Python Execution Service: port 5000 (and 8301 for backwards compatibility)"
if [ -n "$NO_PUBLISH" ]; then
    echo "  - MCP Server (AI): port 8100 (MCP clients: lagernet address, not <box-ip>)"
elif [ "$MCP_PUBLISH_DISABLED" = "1" ] && [ "$BOX_CONFIG_NETWORK" != "host" ]; then
    echo "  - MCP Server (AI): port 8100, NOT published on the host (LAGER_MCP_NO_PUBLISH set; MCP clients: lagernet address)"
else
    echo "  - MCP Server (AI): port 8100 (MCP clients: http://<box-ip>:8100/mcp)"
fi
echo "  - Debug Service: port 8765"
if [ "$UART_SERVICE_DISABLED" = "1" ]; then
    echo "  - UART HTTP+WebSocket: DISABLED (LAGER_DISABLE_UART_SERVICE set; port 9000 free on the host)"
else
    echo "  - UART HTTP+WebSocket: port 9000"
fi
echo "  - Remote PDB: ports 8081-8090"
echo "  - Debug GDB / SWO / Telnet (J-Link or OpenOCD): ports 2331-2342 (3 per slot × 4 slots)"
echo "  - OpenOCD interactive telnet: ports 4444-4447 (one per slot)"
echo "  - OpenOCD TCL/RPC: ports 6666-6669 (one per slot)"
echo "  - RTT telnet (J-Link or OpenOCD): ports 9090-9097 (2 channels × 4 slots)"
echo ""
echo "IMPORTANT: The controller container is NO LONGER NEEDED!"
echo "  All functionality has been moved to the lager container."
echo ""
docker ps --filter "name=lager"

# The container is up either way — that is deliberate, a box must never be left
# down by a bad config. But if any box_config renderer failed above, the config
# on disk is NOT what this container is running, so exit non-zero to say so.
#
# Exit 3 specifically, not 1: a failed `docker run` (exit 1) means the container
# is GONE and `lager box config apply` must roll back to the last good config.
# Here the container is healthy and the fault is environmental (typically
# /etc/lager not writable by this user), so rolling back and re-bouncing would
# fail in exactly the same way. Exit 3 tells apply: report the failure, do not
# stamp the applied-hash, do not roll back.
if [ "$BOX_CONFIG_RENDER_FAILED" = "1" ]; then
    echo ""
    echo "[ERROR] The container is running, but box_config.json was NOT applied"
    echo "        (one or more renderers failed above)."
    echo "        If this is a permissions error on /etc/lager, repair it with:"
    echo "            lager update --box <BOX>"
    exit 3
fi
