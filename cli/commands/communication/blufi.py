# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.blufi.commands

    Commands for BluFi - ESP32 WiFi provisioning over BLE
"""
from __future__ import annotations

import json

import click

from ...core.group_usage import LagerGroup
from ...core.param_types import FiniteFloatRange
from ...core.net_helpers import resolve_box_locked, post_box_command, reply_object


@click.group(name='blufi', cls=LagerGroup)
def blufi():
    """Provision ESP32 WiFi credentials over BLE (BluFi protocol)"""
    pass


def _say(*args, **kwargs):
    """Print a line of the text output; JSON mode prints the box result instead."""
    from ...output import errors_as_json
    if not errors_as_json():
        click.secho(*args, **kwargs)


def _post_blufi(ctx: click.Context, box_ip: str, action: str,
                http_timeout: float, **params) -> dict:
    """POST one action to :9000/blufi/command and return the response."""
    from ...output import errors_as_json
    # In JSON mode the box result, printed by post_box_command, is the output.
    return post_box_command(
        ctx, box_ip, "/blufi/command", action,
        quiet=not errors_as_json(), http_timeout=http_timeout, **params,
    )


def _print_json(value: dict) -> None:
    _say("\nJSON Output:")
    _say(json.dumps(value, indent=2))


@blufi.command('scan')
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--timeout', required=False, help='Total time box will spend scanning for BluFi devices', default=10.0, type=FiniteFloatRange(min=0), show_default=True)
@click.option('--name-contains', required=False, help='Filter devices to those whose name contains this string')
def scan(ctx, box, timeout, name_contains):
    """Scan for BluFi-capable BLE devices"""
    box_ip = resolve_box_locked(ctx, box, 'blufi')

    _say(f"Scanning for BluFi devices for {timeout} seconds...", fg='green')
    result = _post_blufi(
        ctx, box_ip, 'scan',
        http_timeout=timeout + 30.0,
        timeout=timeout,
        name_contains=name_contains,
    )
    devices = reply_object(result, 'scan').get('devices', [])

    _say(f"Found {len(devices)} BluFi device(s)", fg='green')
    if not devices:
        _say("No BluFi devices found!", fg='red')
        return

    _say(f"\n{'Name':<30} {'Address':<17} {'RSSI'}", fg='green')
    _say('-' * 55, fg='green')
    for d in devices:
        name = d.get('name') or d.get('address', '')
        _say(f"{name:<30} {d.get('address', ''):<17} {d.get('rssi', -100)}", fg='green')

    device_data = [
        {'name': d.get('name'), 'address': d.get('address'), 'rssi': d.get('rssi', -100)}
        for d in devices
    ]
    _print_json(device_data)


@blufi.command('connect')
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--timeout', required=False, help='BLE connection timeout in seconds', default=20.0, type=FiniteFloatRange(min=0), show_default=True)
@click.argument('device_name', required=True)
def connect(ctx, box, timeout, device_name):
    """Connect to a BluFi device and retrieve version and status"""
    box_ip = resolve_box_locked(ctx, box, 'blufi')

    _say(f"Connecting to BluFi device: {device_name}", fg='green')
    result = _post_blufi(
        ctx, box_ip, 'connect',
        http_timeout=timeout + 40.0,
        device_name=device_name,
        timeout=timeout,
    )
    value = reply_object(result, 'connect')

    _say(f"[OK] Connected to {device_name}", fg='green')
    _say("\nDevice Info:", fg='green')
    _say(f"  Version:    {value.get('version') or 'N/A'}", fg='green')
    _say(f"  Op Mode:    {value.get('opModeName')}", fg='green')
    _say(f"  STA Conn:   {value.get('staConnName')}", fg='green')
    _say(f"  SoftAP:     {value.get('softAPConn')}", fg='green')
    _print_json(value)


@blufi.command('provision')
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--timeout', required=False, help='BLE connection timeout in seconds', default=20.0, type=FiniteFloatRange(min=0), show_default=True)
@click.option('--ssid', required=True, help='WiFi network SSID to provision')
@click.option('--password', required=True, help='WiFi network password')
@click.argument('device_name', required=True)
def provision(ctx, box, timeout, ssid, password, device_name):
    """Provision WiFi credentials to a BluFi device"""
    box_ip = resolve_box_locked(ctx, box, 'blufi')

    _say(f"Provisioning '{ssid}' to BluFi device: {device_name}", fg='green')
    # Provisioning blocks box-side through connect + security negotiation +
    # credential push + the target joining WiFi — budget well past all of it.
    result = _post_blufi(
        ctx, box_ip, 'provision',
        http_timeout=timeout + 90.0,
        device_name=device_name,
        timeout=timeout,
        ssid=ssid,
        password=password,
    )
    value = reply_object(result, 'provision')

    _say(f"\n[OK] Device connected to '{ssid}' successfully!", fg='green')
    _print_json(value)


@blufi.command('wifi-scan')
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--timeout', required=False, help='BLE connection timeout in seconds', default=20.0, type=FiniteFloatRange(min=0), show_default=True)
@click.option('--scan-timeout', required=False, help='WiFi scan duration on device in seconds', default=15.0, type=FiniteFloatRange(min=0), show_default=True)
@click.argument('device_name', required=True)
def wifi_scan(ctx, box, timeout, scan_timeout, device_name):
    """Scan for WiFi networks via a BluFi device"""
    box_ip = resolve_box_locked(ctx, box, 'blufi')

    _say(f"Requesting WiFi scan via {device_name} (timeout={scan_timeout}s)...", fg='green')
    result = _post_blufi(
        ctx, box_ip, 'wifi_scan',
        http_timeout=timeout + scan_timeout + 60.0,
        device_name=device_name,
        timeout=timeout,
        scan_timeout=scan_timeout,
    )
    value = reply_object(result, 'wifi_scan')
    networks = value.get('networks', [])

    _say(f"Found {len(networks)} network(s)", fg='green')
    if not networks:
        _say("No WiFi networks found!", fg='red')
        _print_json(value)
        return

    _say(f"\n{'SSID':<32} {'RSSI'}", fg='green')
    _say('-' * 40, fg='green')
    for net in networks:
        _say(f"{net.get('ssid', '???'):<32} {net.get('rssi', -100)}", fg='green')

    _print_json(value)


@blufi.command('status')
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--timeout', required=False, help='BLE connection timeout in seconds', default=20.0, type=FiniteFloatRange(min=0), show_default=True)
@click.argument('device_name', required=True)
def status(ctx, box, timeout, device_name):
    """Get WiFi connection status from a BluFi device"""
    box_ip = resolve_box_locked(ctx, box, 'blufi')

    result = _post_blufi(
        ctx, box_ip, 'status',
        http_timeout=timeout + 40.0,
        device_name=device_name,
        timeout=timeout,
    )
    value = reply_object(result, 'status')

    _say("\nWiFi Status:", fg='green')
    _say(f"  Op Mode:    {value.get('opModeName')}", fg='green')
    _say(f"  STA Conn:   {value.get('staConnName')}", fg='green')
    _say(f"  SoftAP:     {value.get('softAPConn')}", fg='green')
    _print_json(value)


@blufi.command('version')
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option('--timeout', required=False, help='BLE connection timeout in seconds', default=20.0, type=FiniteFloatRange(min=0), show_default=True)
@click.argument('device_name', required=True)
def version(ctx, box, timeout, device_name):
    """Get firmware version from a BluFi device"""
    box_ip = resolve_box_locked(ctx, box, 'blufi')

    result = _post_blufi(
        ctx, box_ip, 'version',
        http_timeout=timeout + 40.0,
        device_name=device_name,
        timeout=timeout,
    )
    value = reply_object(result, 'version')

    _say(f"\nFirmware Version: {value.get('version') or 'N/A'}", fg='green')
    _print_json(value)
