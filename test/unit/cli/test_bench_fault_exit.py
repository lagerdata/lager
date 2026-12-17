# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Exit 12, ``bench_fault``: the bench failed, not the firmware.

* ``cli.exit_codes`` has ``BENCH_FAULT = 12`` named ``bench_fault``.
* A net command whose instrument fails exits 12, and the JSON envelope's
  ``details`` names the net and instrument. The box says so in a ``fault``
  object on the 502, from ``/net/command``, ``/supply/command``,
  ``/battery/command`` and ``/usb/command``. A ``fault`` that says
  ``bench_fault: false`` and no refusal ``reason`` (an instrument not ready
  yet) stays exit 1, and so does a 502 with no ``fault`` from an older box,
  whose text cannot tell the two apart. An instrument that is missing from
  USB stays exit 3.
* A box script (``run_script_json``) that exits 12 carries the instrument from
  the box excepthook's ``{"bench_fault": ...}`` line into the envelope.
* An envelope with no details is unchanged: no ``details`` key.
"""

from __future__ import annotations

import importlib
import json

import click
import pytest
from click.testing import CliRunner

from cli import exit_codes, output
from cli.core import net_helpers


def _lines(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestExitCode:
    def test_named(self):
        assert exit_codes.BENCH_FAULT == 12
        assert exit_codes.name_for(12) == 'bench_fault'

    def test_envelope_without_details_is_unchanged(self):
        body = output.error_envelope('x', exit_code=1)['error']
        assert 'details' not in body
        assert list(body) == ['code', 'exit_code', 'problem', 'fixes', 'lager_version']

    def test_envelope_details(self):
        body = output.error_envelope('x', exit_code=12, details={'instrument': 'Rigol_DP821'})
        assert body['error']['code'] == 'bench_fault'
        assert body['error']['details'] == {'instrument': 'Rigol_DP821'}


class _Resp:
    headers: dict = {}

    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def net_command(monkeypatch):
    """Run post_net_command against one canned reply; return the CliRunner result."""
    import requests
    monkeypatch.setattr('cli.box_storage._check_gateway', lambda resp, ip, **k: resp)
    monkeypatch.setattr('cli.gateway_auth.auth_headers_for_box', lambda ip, **k: {})

    def run(status, body, mode='json'):
        monkeypatch.setattr(requests, 'post', lambda url, **k: _Resp(status, body))

        @click.command()
        @click.pass_context
        def cmd(ctx):
            output.set_mode(mode)
            net_helpers.post_net_command(ctx, '192.0.2.10', 'vbat', 'voltage')
        return CliRunner().invoke(cmd, [])

    return run


class TestNetCommand:
    def test_current_box_fault_is_12_and_names_the_instrument(self, net_command):
        result = net_command(502, {
            'success': False, 'error': 'Hardware error: no reply from supply',
            'fault': {'bench_fault': True, 'net': 'vbat', 'role': 'power-supply',
                      'instrument': 'Rigol_DP821', 'address': 'USB0::1::INSTR'},
        })
        assert result.exit_code == exit_codes.BENCH_FAULT
        envelope = _lines(result.stderr)[0]['error']
        assert envelope['code'] == 'bench_fault'
        assert envelope['problem'] == 'Hardware error: no reply from supply'
        assert envelope['details'] == {'net': 'vbat', 'role': 'power-supply',
                                       'instrument': 'Rigol_DP821',
                                       'address': 'USB0::1::INSTR'}
        assert 'Rigol_DP821' in envelope['cause'] and 'bench fault' in envelope['cause']

    def test_older_box_without_fault_stays_1(self, net_command):
        # An older box's 502 reads the same for a dead instrument and for a
        # safety-limit refusal, so it is not called a bench fault.
        result = net_command(502, {'success': False, 'error': 'Hardware error: timeout'})
        assert result.exit_code == exit_codes.FAILURE
        assert 'details' not in _lines(result.stderr)[0]['error']

    def test_not_a_bench_fault_without_a_reason_stays_1(self, net_command):
        # A fault with a safety_* reason exits 11 (test_policy_refusal_exit.py).
        result = net_command(502, {
            'success': False, 'error': 'Hardware error: 6.0 V is over the 5.0 V limit',
            'fault': {'bench_fault': False, 'net': 'vbat', 'role': 'power-supply'},
        })
        assert result.exit_code == exit_codes.FAILURE
        assert _lines(result.stderr)[0]['error']['code'] == 'failure'

    def test_not_ready_stays_1(self, net_command):
        result = net_command(502, {
            'success': False, 'error': 'PicoScope is still opening',
            'fault': {'bench_fault': False, 'net': 'vbat', 'role': 'scope'},
        })
        assert result.exit_code == exit_codes.FAILURE

    def test_missing_instrument_stays_not_found(self, net_command):
        result = net_command(502, {
            'success': False, 'error': 'Hardware error: Device not found at USB0::1',
            'fault': {'bench_fault': True, 'net': 'vbat'},
        })
        assert result.exit_code == exit_codes.NOT_FOUND

    def test_other_statuses_unchanged(self, net_command):
        assert net_command(500, {'success': False, 'error': 'boom'}).exit_code == 1
        assert net_command(404, {'success': False, 'error': "Net 'x' not found"}).exit_code == 3

    def test_text_mode(self, net_command):
        result = net_command(502, {
            'success': False, 'error': 'Hardware error: no reply',
            'fault': {'bench_fault': True, 'net': 'vbat', 'instrument': 'Rigol_DP821'},
        }, mode='text')
        assert result.exit_code == exit_codes.BENCH_FAULT
        assert 'Error: Hardware error: no reply' in result.stderr
        assert ('The instrument Rigol_DP821 on net vbat failed. This is a bench fault, '
                'not a firmware failure.') in result.stderr
        assert 'details' not in result.stderr


class TestRunScriptJson:
    def _run(self, monkeypatch, stderr=b'', code=12):
        from cli.core.utils import StreamDatatypes

        def fake(ctx, path, box, *a, callback=None, **k):
            state = None
            for item in ((StreamDatatypes.STDERR, stderr), (StreamDatatypes.EXIT, code)):
                done, state = callback(*item, state)
                if done:
                    return state
        python_mod = importlib.import_module('cli.commands.development.python')
        monkeypatch.setattr(python_mod, 'run_python_internal', fake)

        @click.command()
        @click.pass_context
        def cmd(ctx):
            output.set_mode('json')
            net_helpers.run_backend(ctx, '192.0.2.10', 'scope.py', 'measure_freq',
                                    netname='scope1', mcu=None)
        return CliRunner().invoke(cmd, [])

    def test_fault_line_goes_into_details(self, monkeypatch):
        fault = {'bench_fault': {'type': 'SupplyBackendError', 'error': '[visa] no reply',
                                 'instrument': 'DP821', 'backend': 'visa'}}
        stderr = (b'Traceback (most recent call last):\n'
                  b'lager.exceptions.SupplyBackendError: [visa] no reply\n'
                  + json.dumps(fault).encode() + b'\n')
        result = self._run(monkeypatch, stderr=stderr)
        assert result.exit_code == exit_codes.BENCH_FAULT
        envelope = _lines(result.stderr)[0]['error']
        assert envelope['code'] == 'bench_fault'
        assert envelope['problem'] == '[visa] no reply'
        assert envelope['details'] == {'instrument': 'DP821', 'backend': 'visa',
                                       'net': 'scope1'}

    def test_exit_12_without_the_line(self, monkeypatch):
        result = self._run(monkeypatch, stderr=b'something broke\n')
        assert result.exit_code == exit_codes.BENCH_FAULT
        envelope = _lines(result.stderr)[0]['error']
        assert envelope['problem'] == 'something broke'
        assert envelope['details'] == {'net': 'scope1'}

    def test_exit_1_is_unchanged(self, monkeypatch):
        result = self._run(monkeypatch, stderr=b'AssertionError: 3.1 != 3.3\n', code=1)
        assert result.exit_code == exit_codes.FAILURE
        assert 'details' not in _lines(result.stderr)[0]['error']


@pytest.fixture
def call(monkeypatch):
    """Call one command's request function against one canned :9000 reply."""
    import requests
    monkeypatch.setattr('cli.box_storage._check_gateway', lambda resp, ip, **k: resp)
    monkeypatch.setattr('cli.gateway_auth.auth_headers_for_box', lambda ip, **k: {})

    def run(status, body, fn):
        monkeypatch.setattr(requests, 'post', lambda url, **k: _Resp(status, body))

        @click.command()
        @click.pass_context
        def cmd(ctx):
            output.set_mode('json')
            fn(ctx)
        return CliRunner().invoke(cmd, [])

    return run


_SUPPLY_FAULT = {
    'success': False, 'error': 'Hardware service error: no reply',
    'fault': {'bench_fault': True, 'net': 'vbat', 'role': 'power-supply',
              'instrument': 'Rigol_DP821'},
}


class TestOtherEndpoints:
    def _supply(self, ctx):
        supply = importlib.import_module('cli.commands.power.supply')
        supply._run_backend(ctx, '192.0.2.10', 'enable', netname='vbat')

    def _battery(self, ctx):
        battery = importlib.import_module('cli.commands.power.battery')
        battery._run_backend(ctx, '192.0.2.10', 'enable', netname='vbat')

    def _usb(self, ctx):
        usb = importlib.import_module('cli.commands.communication.usb')
        usb._invoke_remote(ctx, 'port1', '192.0.2.10', 'on')

    def test_supply_bench_fault(self, call):
        result = call(502, _SUPPLY_FAULT, self._supply)
        assert result.exit_code == exit_codes.BENCH_FAULT, result.output
        envelope = _lines(result.stderr)[-1]['error']
        assert envelope['code'] == 'bench_fault'
        assert envelope['details'] == {'net': 'vbat', 'role': 'power-supply',
                                       'instrument': 'Rigol_DP821'}

    def test_supply_safety_refusal_stays_1(self, call):
        body = dict(_SUPPLY_FAULT, fault={'bench_fault': False, 'net': 'vbat'})
        result = call(502, body, self._supply)
        assert result.exit_code == exit_codes.FAILURE, result.output

    def test_supply_older_box_stays_1(self, call):
        body = {'success': False, 'error': 'Hardware service error: no reply'}
        result = call(502, body, self._supply)
        assert result.exit_code == exit_codes.FAILURE, result.output

    def test_battery_bench_fault(self, call):
        body = dict(_SUPPLY_FAULT, fault={'bench_fault': True, 'net': 'vbat', 'role': 'battery'})
        result = call(502, body, self._battery)
        assert result.exit_code == exit_codes.BENCH_FAULT, result.output

    def test_usb_bench_fault(self, call):
        body = {'success': False, 'error': 'backend: hub stopped answering',
                'fault': {'bench_fault': True, 'net': 'port1', 'role': 'usb'}}
        result = call(502, body, self._usb)
        assert result.exit_code == exit_codes.BENCH_FAULT, result.output
        assert _lines(result.stderr)[-1]['error']['details'] == {'net': 'port1', 'role': 'usb'}
