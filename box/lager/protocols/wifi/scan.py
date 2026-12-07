#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
WiFi scan implementation for box execution
This file should be copied to the lager_box_python container
"""
import subprocess
import json
import re
import sys

def scan_wifi_networks(interface='wlan0'):
    """Scan for available WiFi networks"""
    try:
        # Try iwlist scan first
        result = subprocess.run(['iwlist', interface, 'scan'], capture_output=True, text=True)

        if result.returncode != 0:
            # Try nmcli as fallback
            # Terse output with named fields: the default table has a RATE
            # column with a space in it ("54 Mbit/s"), an IN-USE column that
            # is blank on all but one row, and SSIDs that may contain spaces,
            # so splitting it on whitespace misreads every column.
            result = subprocess.run(
                ['nmcli', '-t', '-f', 'BSSID,SSID,SIGNAL,SECURITY', 'dev', 'wifi'],
                capture_output=True, text=True)
            if result.returncode == 0:
                return parse_nmcli_output(result.stdout)
            else:
                return {"error": "Could not scan for networks"}

        return parse_iwlist_output(result.stdout)

    except Exception as e:
        return {"error": f"WiFi scan failed: {str(e)}"}

def parse_iwlist_output(output):
    """Parse iwlist scan output"""
    networks = []
    current_network = {}

    for line in output.split('\n'):
        line = line.strip()

        if 'Cell' in line and 'Address:' in line:
            # Start of new network entry
            if current_network:
                networks.append(current_network)
            current_network = {'address': line.split('Address: ')[1]}

        elif 'ESSID:' in line:
            essid_match = re.search(r'ESSID:"([^"]*)"', line)
            if essid_match:
                current_network['ssid'] = essid_match.group(1)

        elif 'Signal level=' in line:
            # iwlist prints the unit after a space ("Signal level=-40 dBm"),
            # or a relative level ("Signal level=60/100") on some drivers.
            dbm_match = re.search(r'Signal level=(-?\d+)\s*dBm', line)
            ratio_match = re.search(r'Signal level=(\d+)/(\d+)', line)
            if dbm_match:
                # Convert to approximate percentage
                dbm = int(dbm_match.group(1))
                current_network['strength'] = min(100, max(0, (dbm + 100) * 2))
            elif ratio_match and int(ratio_match.group(2)) > 0:
                level, scale = int(ratio_match.group(1)), int(ratio_match.group(2))
                current_network['strength'] = min(100, level * 100 // scale)
            else:
                current_network['strength'] = 50  # Default

        elif 'Encryption key:' in line:
            if 'off' in line:
                current_network['security'] = 'Open'
            else:
                current_network['security'] = 'Secured'

    # Add the last network
    if current_network:
        networks.append(current_network)

    return {"access_points": networks}

def _split_terse(line):
    """Split one ``nmcli -t`` line on its unescaped ':' separators.

    Terse mode escapes a ':' or '\\' inside a value with a backslash, which
    is how a BSSID such as ``AA\\:BB\\:...`` reaches us.
    """
    fields, current, escaped = [], [], False
    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == '\\':
            escaped = True
        elif ch == ':':
            fields.append(''.join(current))
            current = []
        else:
            current.append(ch)
    fields.append(''.join(current))
    return fields

def parse_nmcli_output(output):
    """Parse ``nmcli -t -f BSSID,SSID,SIGNAL,SECURITY dev wifi`` output"""
    networks = []

    for line in output.splitlines():
        parts = _split_terse(line)
        if len(parts) != 4:
            continue
        bssid, ssid, signal, security = parts
        networks.append({
            'ssid': ssid if ssid and ssid != '--' else 'Hidden',
            'address': bssid,
            'strength': int(signal) if signal.isdigit() else 50,
            'security': 'Secured' if security and security != '--' else 'Open',
        })

    return {"access_points": networks}

def format_networks_table(networks):
    """Format networks in a table"""
    if not networks:
        return "No networks found!"

    lines = []
    lines.append(f"{'SSID':<25} {'Security':<10} {'Strength'}")
    lines.append("-" * 50)

    # Sort by signal strength (descending)
    sorted_networks = sorted(networks, key=lambda x: x.get('strength', 0), reverse=True)

    for net in sorted_networks:
        ssid = net.get('ssid', 'Unknown')[:24]
        security = net.get('security', 'Unknown')
        strength = net.get('strength', 0)
        lines.append(f"{ssid:<25} {security:<10} {strength}%")

    return '\n'.join(lines)

def main():
    """Main function"""
    try:
        interface = 'wlan0'
        if len(sys.argv) >= 2:
            interface = sys.argv[1]

        print(f"Scanning for WiFi networks on {interface}...")

        result = scan_wifi_networks(interface)

        if 'error' in result:
            print(f"Error: {result['error']}")
            print(json.dumps(result))
            return

        networks = result.get('access_points', [])

        print(f"\nFound {len(networks)} network(s):")
        print(format_networks_table(networks))

        print(f"\nJSON Output:")
        print(json.dumps(result, indent=2))

    except Exception as e:
        error_result = {"error": f"WiFi scan failed: {str(e)}"}
        print(json.dumps(error_result))

# Alias for compatibility
scan_wifi = scan_wifi_networks

if __name__ == "__main__":
    main()