#!/bin/bash
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
#
# Point Docker's container DNS at the box's real uplink resolvers. Runs on the box.
#
# On a systemd-resolved box, /etc/resolv.conf lists only the 127.0.0.53 stub, which
# a container cannot use, so Docker falls back to 8.8.8.8; where that resolver is
# unreachable, `docker build` cannot resolve github.com/pypi and the image build
# dies partway through. systemd-resolved's own resolv.conf names the real upstream
# servers, so we merge those into daemon.json. configure_docker_dns.py decides
# which of them Docker can actually use, and puts Tailscale's resolver first on a
# box whose Tailscale DNS is on (see the docstring there).
#
# This is an optimization, so it must never leave the box worse off than it found
# it: if Docker will not come back with the new config, the previous daemon.json is
# restored and Docker is restarted on it before we exit non-zero.
#
# Every privileged action here is one the box's sudoers file already grants
# NOPASSWD (see setup_and_deploy_box.sh): `install` from the fixed path
# /tmp/lager_daemon.json, `systemctl restart docker`, and
# `systemctl reset-failed docker.service docker.socket` -- the last of which is
# best-effort, so a box whose sudoers predates that grant just skips it.
# Staging anywhere else --
# a mktemp path, say -- silently falls outside the grant and makes every run prompt
# for a password. Snapshot and restore therefore route through that same path, and
# the backup lives in /tmp, where no privileges are needed to write it.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DAEMON_JSON="${DAEMON_JSON:-/etc/docker/daemon.json}"
RESOLV_CONF="${RESOLV_CONF:-/run/systemd/resolve/resolv.conf}"
STAGED="${STAGED:-/tmp/lager_daemon.json}"
BACKUP="${BACKUP:-/tmp/lager_daemon.json.bak}"
TAILSCALE_BIN="${TAILSCALE_BIN:-tailscale}"

rm -f "$STAGED" "$BACKUP" 2>/dev/null || true
trap 'rm -f "$STAGED" "$BACKUP" 2>/dev/null || true' EXIT

python3 "${SCRIPT_DIR}/configure_docker_dns.py" \
    --resolv-conf "$RESOLV_CONF" --daemon-json "$DAEMON_JSON" --out "$STAGED" \
    --tailscale-bin "$TAILSCALE_BIN"

# Snapshot the current config so a failed restart can be undone. daemon.json is
# world-readable, so this needs no sudo. Track whether there was one at all.
if [ -f "$DAEMON_JSON" ]; then
    HAD_CONFIG=1
    cp -f "$DAEMON_JSON" "$BACKUP"
else
    HAD_CONFIG=0
fi

restart_docker() {
    # `reset-failed` first, every time. docker.service ships StartLimitBurst=3 /
    # StartLimitInterval=60s, and a fresh install legitimately starts it several
    # times inside that window -- the package postinst, the installer's
    # pre-flight restart, then this one. Trip the limit and systemd latches the
    # unit into "failed (start-limit-hit)", where every further restart fails
    # instantly WITHOUT attempting a start. That takes down the rollback below
    # too: the restore would put the old daemon.json back and still leave the
    # daemon dead. Clearing the counter first is what makes both paths work.
    sudo systemctl reset-failed docker.service docker.socket 2>/dev/null || true
    sudo systemctl restart docker
}

daemon_is_up() {
    # `systemctl is-active` reads the unit's own state: unlike `docker info` it
    # needs neither root nor docker-group membership, which a freshly added user
    # may not have picked up in this SSH session yet.
    local _
    for _ in 1 2 3 4 5; do
        if systemctl is-active --quiet docker; then
            return 0
        fi
        sleep 1
    done
    return 1
}

restore_previous() {
    # Where there was no daemon.json, an empty object restores Docker's defaults --
    # which is what the absent file meant. We write that rather than removing the
    # file because `rm` on /etc/docker is not in the sudoers grant, and a recovery
    # path that stops to ask for a password is a recovery path that does not run.
    if [ "$HAD_CONFIG" -eq 1 ]; then
        cp -f "$BACKUP" "$STAGED"
    else
        echo '{}' > "$STAGED"
    fi
    sudo install -m 0644 "$STAGED" "$DAEMON_JSON" \
        || echo "WARNING: could not restore ${DAEMON_JSON}" >&2
    restart_docker || true
}

# Nothing to do when the staged config already matches what Docker runs. A
# restart takes down every container on the box, including ones this script
# does not manage and cannot bring back, so an unchanged daemon.json must not
# cost one. The rollback path below is deliberately untouched: it still runs
# whenever an install actually happens.
if [ "$HAD_CONFIG" -eq 1 ] && cmp -s "$STAGED" "$DAEMON_JSON"; then
    echo "Docker DNS configuration is already correct. Docker keeps running."
    exit 0
fi

sudo install -m 0644 "$STAGED" "$DAEMON_JSON"

if ! restart_docker || ! daemon_is_up; then
    restore_previous
    echo "ERROR: Docker would not start with the new DNS configuration." >&2
    echo "       Restored the previous ${DAEMON_JSON} and restarted Docker." >&2
    exit 1
fi

echo "Docker restarted with the new DNS configuration"
