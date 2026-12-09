# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the parsers behind the box WiFi scan
(box/lager/protocols/wifi/scan.py): ``parse_iwlist_output``,
``parse_nmcli_output`` and ``format_networks_table``.

The text is what ``iwlist <iface> scan`` and
``nmcli -t -f BSSID,SSID,SIGNAL,SECURITY dev wifi`` print. No radio,
subprocess or network is touched.
"""

import importlib.util
import os

import pytest

_SCAN_PY = os.path.join(
    os.path.dirname(__file__), '..', '..', '..',
    'box', 'lager', 'protocols', 'wifi', 'scan.py')

# Load scan.py on its own: the package __init__ pulls in the router client
# and its HTTP dependencies, which these pure parsers do not need.
_spec = importlib.util.spec_from_file_location('_wifi_scan_under_test', _SCAN_PY)
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)


IWLIST_TWO_CELLS = """\
wlan0     Scan completed :
          Cell 01 - Address: AA:BB:CC:DD:EE:01
                    Channel:6
                    Quality=60/70  Signal level=-40 dBm
                    Encryption key:on
                    ESSID:"Lab Net"
          Cell 02 - Address: AA:BB:CC:DD:EE:02
                    Channel:11
                    Quality=20/70  Signal level=-85 dBm
                    Encryption key:off
                    ESSID:"guest"
"""


class TestParseIwlist:
    def test_each_cell_becomes_one_network(self):
        aps = scan.parse_iwlist_output(IWLIST_TWO_CELLS)['access_points']
        assert [ap['address'] for ap in aps] == [
            'AA:BB:CC:DD:EE:01', 'AA:BB:CC:DD:EE:02']
        assert [ap['ssid'] for ap in aps] == ['Lab Net', 'guest']

    def test_dbm_with_space_before_unit_is_read(self):
        # "Signal level=-40 dBm": (-40 + 100) * 2 = 120, capped at 100;
        # -85 dBm gives 30. Neither may fall back to the default of 50.
        aps = scan.parse_iwlist_output(IWLIST_TWO_CELLS)['access_points']
        assert [ap['strength'] for ap in aps] == [100, 30]

    def test_dbm_mid_range_and_floor(self):
        out = ("Cell 01 - Address: 01\n Signal level=-70 dBm\n"
               "Cell 02 - Address: 02\n Signal level=-110 dBm\n")
        aps = scan.parse_iwlist_output(out)['access_points']
        assert [ap['strength'] for ap in aps] == [60, 0]

    def test_relative_level_is_scaled_to_percent(self):
        out = ("Cell 01 - Address: 01\n Quality:3  Signal level=60/100\n"
               "Cell 02 - Address: 02\n Signal level=45/70\n")
        aps = scan.parse_iwlist_output(out)['access_points']
        assert [ap['strength'] for ap in aps] == [60, 64]

    def test_unreadable_level_defaults_to_50(self):
        out = "Cell 01 - Address: 01\n Signal level=unknown\n"
        aps = scan.parse_iwlist_output(out)['access_points']
        assert aps[0]['strength'] == 50

    def test_zero_scale_does_not_divide_by_zero(self):
        out = "Cell 01 - Address: 01\n Signal level=5/0\n"
        aps = scan.parse_iwlist_output(out)['access_points']
        assert aps[0]['strength'] == 50

    def test_encryption_key_sets_security(self):
        aps = scan.parse_iwlist_output(IWLIST_TWO_CELLS)['access_points']
        assert [ap['security'] for ap in aps] == ['Secured', 'Open']

    def test_empty_essid_is_kept_empty(self):
        out = 'Cell 01 - Address: 01\n ESSID:""\n'
        aps = scan.parse_iwlist_output(out)['access_points']
        assert aps[0]['ssid'] == ''

    def test_no_cells(self):
        assert scan.parse_iwlist_output('wlan0  No scan results\n') == {
            'access_points': []}


class TestParseNmcli:
    def test_escaped_bssid_colons_stay_in_the_address(self):
        out = 'AA\\:BB\\:CC\\:DD\\:EE\\:FF:Lab Net:72:WPA2\n'
        assert scan.parse_nmcli_output(out) == {'access_points': [{
            'ssid': 'Lab Net',
            'address': 'AA:BB:CC:DD:EE:FF',
            'strength': 72,
            'security': 'Secured',
        }]}

    def test_escaped_colon_and_backslash_inside_ssid(self):
        out = 'AA\\:BB\\:CC\\:DD\\:EE\\:FF:a\\:b\\\\c:40:\n'
        ap = scan.parse_nmcli_output(out)['access_points'][0]
        assert ap['ssid'] == 'a:b\\c'
        assert ap['strength'] == 40

    def test_hidden_and_open(self):
        out = ('AA\\:BB\\:CC\\:DD\\:EE\\:01::55:--\n'
               'AA\\:BB\\:CC\\:DD\\:EE\\:02:--:55:\n')
        aps = scan.parse_nmcli_output(out)['access_points']
        assert [ap['ssid'] for ap in aps] == ['Hidden', 'Hidden']
        assert [ap['security'] for ap in aps] == ['Open', 'Open']

    def test_non_numeric_signal_defaults_to_50(self):
        out = 'AA\\:BB\\:CC\\:DD\\:EE\\:01:x:--:WPA2\n'
        assert scan.parse_nmcli_output(out)['access_points'][0][
            'strength'] == 50

    @pytest.mark.parametrize('line', [
        '',
        'only:three:fields',
        'AA\\:BB:x:50:WPA2:extra',
    ])
    def test_line_without_four_fields_is_skipped(self, line):
        assert scan.parse_nmcli_output(line + '\n') == {'access_points': []}


class TestFormatNetworksTable:
    def test_empty(self):
        assert scan.format_networks_table([]) == 'No networks found!'

    def test_sorted_by_strength_descending(self):
        table = scan.format_networks_table([
            {'ssid': 'weak', 'security': 'Open', 'strength': 10},
            {'ssid': 'strong', 'security': 'Secured', 'strength': 90},
            {'ssid': 'mid', 'security': 'Open', 'strength': 50},
        ])
        rows = table.splitlines()[2:]
        assert [r.split()[0] for r in rows] == ['strong', 'mid', 'weak']
        assert rows[0].endswith('90%')

    def test_long_ssid_truncated_to_24_and_missing_fields(self):
        table = scan.format_networks_table([{'ssid': 'x' * 40}])
        row = table.splitlines()[2]
        assert row.startswith('x' * 24 + ' ')
        assert 'x' * 25 not in row
        assert 'Unknown' in row and row.endswith('0%')
