#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Choose usable upstream resolvers for Docker's container DNS.

Runs on the box under the system python3, so stdlib only.

Docker validates every entry of daemon.json's "dns" list as a bare IP address and
refuses to start -- not warn, not skip the entry -- if one of them does not parse.
A resolver learned over IPv6 router advertisement is a link-local address carrying
a zone id (``fe80::1%3``), which does not parse. Writing one out therefore takes
the daemon down, and it stays down across reboots, because daemon.json is
persistent.

Link-local resolvers are dropped rather than stripped of their zone: a container's
network namespace cannot reach the host's link-local scope, so such an address is
useless to the containers this list exists to serve.

On a box whose Tailscale DNS (MagicDNS) is on, Tailscale's resolver 100.100.100.100
goes first. Docker's embedded resolver forwards a container's queries only to this
list -- never to the host's own resolver -- and a tailnet hostname
(<host>.<tailnet>.ts.net) is answered by 100.100.100.100 alone. Without it, a
container that reaches a control plane by its tailnet name cannot find it, while
the box itself, which asks systemd-resolved, still can. 100.100.100.100 also
forwards every other name to the tailnet's own resolvers.
"""

import argparse
import ipaddress
import json
import os
import shutil
import subprocess

FALLBACKS = ("1.1.1.1", "8.8.8.8")
MAX_UPSTREAM = 3
DEFAULT_RESOLV_CONF = "/run/systemd/resolve/resolv.conf"
DEFAULT_DAEMON_JSON = "/etc/docker/daemon.json"
TAILSCALE_RESOLVER = "100.100.100.100"


def rejection_reason(value):
    """Why `value` is unusable as a Docker DNS server, or None if it is usable."""
    address = value.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "not an IP address"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link-local"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_multicast:
        return "multicast"
    return None


def _nameservers(text):
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "nameserver":
            yield fields[1]


def usable_resolvers(text, max_upstream=MAX_UPSTREAM):
    """Usable resolvers from resolv.conf `text`, in order, deduplicated."""
    servers = []
    for value in _nameservers(text):
        if rejection_reason(value) or value in servers:
            continue
        servers.append(value)
        if len(servers) == max_upstream:
            break
    return servers


def tailscale_dns_in_use(resolv_text, tailscale_bin="tailscale", run=subprocess.run):
    """Whether this box resolves through Tailscale DNS.

    systemd-resolved lists tailscale0's server among the nameservers when
    Tailscale has configured it. When it has not -- Tailscale and
    systemd-resolved can fall out of step, and then the box itself cannot
    resolve tailnet names either -- Tailscale's own prefs still say whether
    Tailscale DNS is wanted (`--accept-dns`, CorpDNS) and Tailscale is up.
    `tailscale debug prefs` needs no root. Anything unreadable answers False,
    which leaves the list as it was before this check existed.
    """
    if TAILSCALE_RESOLVER in _nameservers(resolv_text):
        return True
    path = shutil.which(tailscale_bin)
    if not path:
        return False
    try:
        proc = run([path, "debug", "prefs"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    try:
        prefs = json.loads(proc.stdout)
    except ValueError:
        return False
    return (isinstance(prefs, dict) and prefs.get("CorpDNS") is True
            and prefs.get("WantRunning") is True)


def dns_servers(resolv_text, tailscale_dns=False, max_upstream=MAX_UPSTREAM):
    """The servers for daemon.json, before the fallbacks: Tailscale's resolver
    first when Tailscale DNS is in use, then the usable upstream resolvers, at
    most `max_upstream` in all."""
    if not tailscale_dns:
        return usable_resolvers(resolv_text, max_upstream)
    others = usable_resolvers(resolv_text, max_upstream + 1)
    others = [s for s in others if s != TAILSCALE_RESOLVER]
    return [TAILSCALE_RESOLVER] + others[:max(0, max_upstream - 1)]


def rejected_resolvers(text):
    """(value, reason) pairs for every nameserver we refuse to hand to Docker."""
    return [(v, rejection_reason(v)) for v in _nameservers(text) if rejection_reason(v)]


def merge_dns(cfg, servers):
    """Return `cfg` with "dns" set, preserving every operator-set key."""
    dns = list(servers)
    for fallback in FALLBACKS:
        if fallback not in dns:
            dns.append(fallback)
    merged = dict(cfg)
    merged["dns"] = dns
    return merged


def load_daemon_json(path):
    """Existing daemon.json, or {} if it is absent, unreadable, or not an object."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        # Docker cannot parse it either, so there is nothing worth preserving.
        return {}
    # Valid JSON that isn't an object (a list, say) is not a config Docker can use,
    # and would break the merge. Same treatment as unparseable.
    return cfg if isinstance(cfg, dict) else {}


def main():
    parser = argparse.ArgumentParser(description="Build Docker's daemon.json DNS config")
    parser.add_argument("--resolv-conf", default=DEFAULT_RESOLV_CONF)
    parser.add_argument("--daemon-json", default=DEFAULT_DAEMON_JSON)
    parser.add_argument("--out", required=True, help="where to write the merged daemon.json")
    parser.add_argument("--tailscale-bin", default="tailscale",
                        help="the tailscale command to ask whether Tailscale DNS is on")
    args = parser.parse_args()

    try:
        with open(args.resolv_conf) as fh:
            resolv = fh.read()
    except OSError:
        resolv = ""

    tailscale_dns = tailscale_dns_in_use(resolv, args.tailscale_bin)
    cfg = merge_dns(load_daemon_json(args.daemon_json),
                    dns_servers(resolv, tailscale_dns=tailscale_dns))

    with open(args.out, "w") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")

    for value, reason in rejected_resolvers(resolv):
        print("Ignoring unusable resolver {} ({})".format(value, reason))
    if tailscale_dns:
        print("Tailscale DNS is on: containers resolve tailnet names through {}".format(
            TAILSCALE_RESOLVER))
    print("Docker container DNS ->", ", ".join(cfg["dns"]))


if __name__ == "__main__":
    main()
