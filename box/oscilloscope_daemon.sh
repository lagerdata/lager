#!/bin/bash
#
# Build the oscilloscope daemon when the binary on this box was not built from
# the Rust sources and PicoTech headers it has now.
#
# Two ways in, one implementation:
#
#   * start_box.sh sources it on every container start. That is the path
#     `lager install`, `lager update`, `box config apply` and a manual restart
#     all share, so it is where a box is guaranteed to get a current daemon.
#
#   * `lager update` runs it on its own (`bash ./oscilloscope_daemon.sh`)
#     after pulling a pre-built image and BEFORE stopping the running
#     container, with LAGER_DAEMON_IMAGE naming that pulled image. The cargo
#     build then happens while the box still serves, and the start_box.sh
#     that follows finds the recorded hash current and skips it. Without
#     this, a daemon change was compiled with the box down: 22 s of downtime
#     on one update whose start was otherwise a few seconds.
#
# Building while the old container runs is safe: the new binary is renamed
# over the old one, so that container keeps its old inode (see the `mv`
# below). It must be built from the image it will run in, for glibc, which
# before the stop exists only as the pulled digest reference -- hence
# LAGER_DAEMON_IMAGE, which defaults to the `lager` tag start_box.sh runs.
#
# Never fatal when sourced: the daemon drives the scopes and nothing else.
# Run on its own it exits 0 when the daemon is current (whether or not it
# had to build), 1 when a build failed, 2 when it built nothing because the
# sources or the image are missing.
#
# Reads THIRD_PARTY_DIR (default ~/third_party). Sets OSCILLOSCOPE_DAEMON,
# the binary's path, for start_box.sh to mount.

# Not `set -u`/`pipefail`: start_box.sh sources this file and would inherit
# them. Its own `set -e` is the only option the code below is written for.
set -e

_OSC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
THIRD_PARTY_DIR="${THIRD_PARTY_DIR:-$HOME/third_party}"
OSCILLOSCOPE_DAEMON="$THIRD_PARTY_DIR/oscilloscope-daemon"
LAGER_DAEMON_IMAGE="${LAGER_DAEMON_IMAGE:-lager}"

# Build the daemon from the Rust sources that came with this checkout, if the
# binary sitting there was not built from them.
#
# start_box.sh sources this file, because start_box.sh is the one path every
# box goes through: `lager install`, `lager update`, `box config apply` and a
# manual restart all end up running it. Building in `lager update` alone meant a freshly provisioned box had no daemon at all,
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
OSCILLOSCOPE_SRC="$_OSC_DIR/oscilloscope-daemon"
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
    # Built in a throwaway container from the image the binary will run in
    # -- start_box.sh mounts it over /usr/local/bin/oscilloscope-daemon, so
    # that image's glibc is the one it has to match. The host has no Rust
    # toolchain at all. That image is `lager` unless LAGER_DAEMON_IMAGE says
    # otherwise; see the top of this file.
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
    #
    # The old binary is removed from the target dir first. The volume is
    # shared across images, so with unchanged sources cargo would otherwise
    # find nothing to do and hand back a binary linked inside some earlier
    # image. Missing output makes cargo relink it here, against this image's
    # toolchain and glibc, while every dependency stays cached.
    docker run --rm -u 0 \
        -e CARGO_HOME=/daemon-cargo -e CARGO_TARGET_DIR=/daemon-target \
        -v lager-daemon-cargo:/daemon-cargo \
        -v lager-daemon-target:/daemon-target \
        -v "$OSCILLOSCOPE_SRC:/src:ro" \
        -v /opt/picoscope:/opt/picoscope:ro \
        -v "$THIRD_PARTY_DIR:/out" \
        "$LAGER_DAEMON_IMAGE" sh -c 'cd /src && rm -f /daemon-target/release/daemon && cargo build --release --locked --package daemon && install -m 0755 /daemon-target/release/daemon /out/.oscilloscope-daemon.new'
}

_osc_result=skipped
if [ -d "$OSCILLOSCOPE_SRC" ] \
   && docker image inspect "$LAGER_DAEMON_IMAGE" >/dev/null 2>&1; then
    mkdir -p "$THIRD_PARTY_DIR"
    # `|| true` on both: this script runs under `set -e`, where a non-zero
    # exit from a command substitution aborts it. Failing to work out
    # whether the daemon is current must not stop the box from starting.
    _osc_new_hash="$(oscilloscope_source_hash || true)"
    _osc_old_hash="$(cat "$OSCILLOSCOPE_HASH_FILE" 2>/dev/null || true)"

    _osc_stale=""
    _osc_result=current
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
                _osc_result=built
                echo "[OK] Oscilloscope daemon built"
            else
                # The build worked but the old binary is still in place, so
                # the daemon is as stale as before: report it, or a caller
                # reads exit 0 as "current" and never retries.
                rm -f "$THIRD_PARTY_DIR/.oscilloscope-daemon.new"
                _osc_result=failed
                echo "WARNING: the oscilloscope daemon built but could not replace"
                echo "         $OSCILLOSCOPE_DAEMON; the previous daemon stays in use."
            fi
        else
            # Never fatal. The daemon drives the scopes and nothing else, so
            # a box that cannot compile it must still come up with
            # everything else working. No hash is recorded, so the next run
            # retries instead of assuming this one succeeded.
            rm -f "$THIRD_PARTY_DIR/.oscilloscope-daemon.new"
            _osc_result=failed
            echo "WARNING: the oscilloscope daemon failed to build."
            echo "         Everything else starts normally; scope support"
            echo "         will use the previous daemon, if any."
        fi
    fi
fi


if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    case "$_osc_result" in
        current|built) exit 0 ;;
        failed) exit 1 ;;
        *) exit 2 ;;
    esac
fi
