# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager router commands

Commands for managing routers as Lager nets.
"""
from __future__ import annotations

import json
from urllib.parse import quote

import click

from ...core.group_usage import LagerGroup
from ...core.net_helpers import (
    resolve_box, resolve_box_locked, post_net_command, json_object, NET_HTTP_PORT,
)

ROUTER_ROLE = "router"

# Router REST calls are quick, but reboot/reset touch the router's own
# management plane and can stall for several seconds.
_ROUTER_HTTP_TIMEOUT = 30.0


def _run_router(ctx: click.Context, box_ip: str, args_dict: dict) -> None:
    """Drive a router net over the box HTTP API (POST :9000/net/command).

    Prints the structured result as indented JSON, matching the old
    impl-script output.
    """
    args_dict = dict(args_dict)
    action = args_dict.pop("action")
    netname = args_dict.pop("netname")
    result = post_net_command(
        ctx, box_ip, netname, action,
        role=ROUTER_ROLE, quiet=True, http_timeout=_ROUTER_HTTP_TIMEOUT,
        **args_dict,
    )
    from ...output import emit
    value = result.get("value")
    emit({"netname": netname, "action": action, "value": value},
         lambda _: click.echo(json.dumps(value, indent=2)))


@click.group(name="router", cls=LagerGroup)
def router():
    """Manage routers as Lager nets"""
    pass


@router.command("add-net")
@click.argument("name")
@click.option("--address", required=True, help="IP address of the router")
@click.option("--username", default="admin", show_default=True, help="Router username")
@click.option("--password", default="", help="Router password")
@click.option("--instrument", default="MikroTik_hAP", show_default=True, help="Router instrument type")
@click.option("--use-ssl", is_flag=True, default=False, help="Use HTTPS instead of HTTP")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def add_net(ctx, name, address, username, password, instrument, use_ssl, box):
    """
    Register a router as a net on the box

    Example:

        lager router add-net router1 --address 192.168.88.1 --username admin --password secret --box mybox
    """
    import requests

    box_ip = resolve_box_locked(ctx, box, 'router')

    net_data = {
        "name": name,
        "role": "router",
        "instrument": instrument,
        "address": address,
        "pin": 0,
        "location": {
            "hostname": address,
            "username": username,
            "password": password,
            "use_ssl": use_ssl,
        },
    }

    # Nets CRUD already lives on the box HTTP API; no impl script needed.
    from ...gateway_auth import auth_headers_for_box
    from ...box_storage import _check_gateway

    # Quoted so a "#" or "?" in the name cannot cut the path short; the box
    # would then read a different name and drop that net as a rename.
    url = f"http://{box_ip}:{NET_HTTP_PORT}/nets/{quote(name, safe='')}"
    try:
        resp = requests.put(url, json=net_data, timeout=10,
                            headers=auth_headers_for_box(box_ip))
        resp = _check_gateway(resp, box_ip)
    except requests.RequestException as e:
        click.secho(f"Error: cannot reach box at {box_ip}:{NET_HTTP_PORT}: {e}",
                    fg="red", err=True)
        ctx.exit(1)

    if resp.status_code != 200:
        error = (json_object(resp) or {}).get("error") or f"HTTP {resp.status_code}"
        click.secho(f"Error: {error}", fg="red", err=True)
        ctx.exit(1)

    click.secho(f"Net '{name}' (router) added on box {box_ip}.", fg="green")


@router.command("connect")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def connect(ctx, netname, box):
    """
    Verify connectivity to a router net

    Example:

        lager router connect router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "connect", "netname": netname})


@router.command("interfaces")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def interfaces(ctx, netname, box):
    """
    List network interfaces on a router net

    Example:

        lager router interfaces router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "interfaces", "netname": netname})


@router.command("wireless-interfaces")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def wireless_interfaces(ctx, netname, box):
    """
    List wireless interfaces and their configuration

    Example:

        lager router wireless-interfaces router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "wireless_interfaces", "netname": netname})


@router.command("wireless-clients", short_help="List connected wireless clients")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def wireless_clients(ctx, netname, box):
    """
    List currently connected wireless clients on a router net.

    Example:

        lager router wireless-clients router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "wireless_clients", "netname": netname})


@router.command("dhcp-leases", short_help="List DHCP leases on a router net")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def dhcp_leases(ctx, netname, box):
    """
    List DHCP leases (devices that have received IP addresses).

    Example:

        lager router dhcp-leases router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "dhcp_leases", "netname": netname})


@router.command("system-info")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def system_info(ctx, netname, box):
    """
    Get system resource information from a router net

    Example:

        lager router system-info router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "system_info", "netname": netname})


@router.command("reboot")
@click.argument("netname")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def reboot(ctx, netname, yes, box):
    """
    Reboot a router net

    Example:

        lager router reboot router1 --box mybox
    """
    from ...output import confirm
    confirm(f"Reboot router '{netname}'?", yes=yes, declined_message="Aborted.")

    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "reboot", "netname": netname})


@router.command("enable-interface")
@click.argument("netname")
@click.argument("interface")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def enable_interface(ctx, netname, interface, box):
    """
    Enable a wireless interface on a router net

    Example:

        lager router enable-interface router1 wlan1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "enable_interface", "netname": netname,
                               "interface": interface})


@router.command("disable-interface")
@click.argument("netname")
@click.argument("interface")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def disable_interface(ctx, netname, interface, box):
    """
    Disable a wireless interface on a router net

    Example:

        lager router disable-interface router1 wlan1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "disable_interface", "netname": netname,
                               "interface": interface})


@router.command("block-internet", short_help="Block all internet access on a router net")
@click.argument("netname")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def block_internet(ctx, netname, box):
    """
    Block all internet access on a router net (drops forwarded traffic).

    Use 'reset' to restore access.

    Example:

        lager router block-internet router1 --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "block_internet", "netname": netname})


@router.command("reset")
@click.argument("netname")
@click.option("--ssid", default=None, help="Baseline SSID to restore on wireless interfaces")
@click.option("--password", default=None, help="Baseline WPA2 password")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def reset(ctx, netname, ssid, password, yes, box):
    """
    Reset a router net to a clean baseline state

    Removes all test-tagged firewall rules, bandwidth limits, and access list
    entries. Re-enables DHCP and all wireless interfaces. If --ssid and
    --password are provided, a fresh baseline WPA2 network is applied.

    Example:

        lager router reset router1 --box mybox
        lager router reset router1 --ssid HomeNet --password secret123 --box mybox
    """
    from ...output import confirm, errors_as_json
    confirm(f"Reset router '{netname}' to baseline?", yes=yes, declined_message="Aborted.")

    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {
        "action": "reset_to_defaults",
        "netname": netname,
        "baseline_ssid": ssid,
        "baseline_pass": password,
    })
    if not errors_as_json():
        click.secho(f"Router '{netname}' reset to baseline.", fg="green")


@router.command("run")
@click.argument("netname")
@click.argument("path")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def run_cmd(ctx, netname, path, box):
    """
    Run an arbitrary router REST API GET call

    PATH is the API path relative to /rest, e.g. /ip/address

    Example:

        lager router run router1 /ip/address --box mybox
    """
    box_ip = resolve_box_locked(ctx, box, 'router')
    _run_router(ctx, box_ip, {"action": "run", "netname": netname, "path": path})
