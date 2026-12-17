# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Exit 11 for every refusal the bench makes on purpose.

* A refusal by a net's safety limits exits 11 (``policy_denied``), like a
  bench-policy refusal: a 502 whose ``fault.reason`` starts with ``safety_``
  from ``/net/command``, ``/supply/command``, ``/battery/command`` or
  ``/usb/command``; a 403 with a ``safety_*`` reason, whichever command got it;
  and a box script that exits 11 after an uncaught refusal.
* The envelope names the rule and the net, and its one fix sends the agent to
  a human. A fault with no reason, from an older box, keeps exit 1.
* ``lager python`` passes a script's exit 11 through.
"""

from __future__ import annotations

import importlib
import json

import click
import pytest
import requests
from click.testing import CliRunner

from cli import exit_codes, output
from cli.agent import policy as policy_doc
from cli.core import net_helpers

LIMIT_502 = {
    'success': False, 'error': "Hardware error: Refused set_voltage(5.0) on net 'VDD'",
    'fault': {'bench_fault': False, 'net': 'VDD', 'role': 'power-supply',
              'reason': 'safety_limit_exceeded'},
}


def _lines(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class _Resp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def call(monkeypatch):
    """Call one command's request function against one canned :9000 reply."""
    monkeypatch.setattr('cli.box_storage._check_gateway', lambda resp, ip, **k: resp)
    monkeypatch.setattr('cli.gateway_auth.auth_headers_for_box', lambda ip, **k: {})

    def run(status, body, fn, mode='json'):
        monkeypatch.setattr(requests, 'post', lambda url, **k: _Resp(status, body))

        @click.command()
        @click.pass_context
        def cmd(ctx):
            output.set_mode(mode)
            fn(ctx)
        return CliRunner().invoke(cmd, [])

    return run


def _net_command(ctx):
    net_helpers.post_net_command(ctx, '192.0.2.10', 'VDD', 'voltage')


def _supply(ctx):
    importlib.import_module('cli.commands.power.supply')._run_backend(
        ctx, '192.0.2.10', 'voltage', netname='VDD')


def _battery(ctx):
    importlib.import_module('cli.commands.power.battery')._run_backend(
        ctx, '192.0.2.10', 'enable', netname='VDD')


def _usb(ctx):
    importlib.import_module('cli.commands.communication.usb')._invoke_remote(
        ctx, 'VDD', '192.0.2.10', 'on')


class TestSafetyRefusal:
    @pytest.mark.parametrize('fn', [_net_command, _supply, _usb])
    def test_502_with_a_safety_reason_is_11(self, call, fn):
        result = call(502, LIMIT_502, fn)
        assert result.exit_code == exit_codes.POLICY_DENIED == 11, result.output
        envelope = _lines(result.stderr)[-1]['error']
        assert envelope['code'] == 'policy_denied'
        assert 'safety_limit_exceeded' in envelope['cause']
        assert 'VDD' in envelope['cause']
        assert envelope['fixes'] == [policy_doc.SAFETY_FIX]

    def test_battery_answers_its_refusal_at_200(self, call):
        result = call(200, LIMIT_502, _battery)
        assert result.exit_code == exit_codes.POLICY_DENIED, result.output

    def test_text_mode(self, call):
        result = call(502, LIMIT_502, _net_command, mode='text')
        assert result.exit_code == exit_codes.POLICY_DENIED
        assert "The net's safety limits do not allow this" in result.stderr

    def test_a_fault_without_a_reason_keeps_exit_1(self, call):
        body = dict(LIMIT_502, fault={'bench_fault': False, 'net': 'VDD'})
        assert call(502, body, _net_command).exit_code == exit_codes.FAILURE

    def test_another_reason_is_not_a_refusal(self, call):
        body = dict(LIMIT_502, fault={'bench_fault': False, 'net': 'VDD', 'reason': 'busy'})
        assert call(502, body, _net_command).exit_code == exit_codes.FAILURE

    def test_a_bench_fault_still_wins_its_own_code(self, call):
        body = dict(LIMIT_502, fault={'bench_fault': True, 'net': 'VDD'})
        assert call(502, body, _net_command).exit_code == exit_codes.BENCH_FAULT


class TestRefusalShapes:
    def test_is_refusal_reason(self):
        assert policy_doc.is_refusal_reason('policy_denied')
        assert policy_doc.is_refusal_reason('safety_destructive_refused')
        assert not policy_doc.is_refusal_reason('net_in_use')
        assert not policy_doc.is_refusal_reason(None)

    def test_fault_refusal_body(self):
        assert policy_doc.fault_refusal_body(LIMIT_502) == {
            'error': LIMIT_502['error'], 'reason': 'safety_limit_exceeded',
            'rule': 'safety_limit_exceeded', 'net': 'VDD'}
        assert policy_doc.fault_refusal_body({'error': 'x'}) is None
        assert policy_doc.fault_refusal_body(None) is None

    def test_a_403_with_a_safety_reason_is_11(self, monkeypatch):
        from cli.errors import LagerError

        def send(adapter, request, **kwargs):
            response = requests.Response()
            response.status_code = 403
            response._content = json.dumps({
                'error': "Refused erase on net 'SWD': allow_destructive is false.",
                'reason': 'safety_destructive_refused', 'net': 'SWD'}).encode()
            response.request = request
            return response

        monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
        with pytest.raises(LagerError) as caught:
            with policy_doc.map_policy_refusals():
                requests.post('http://box:8765/erase')
        assert caught.value.exit_code == exit_codes.POLICY_DENIED
        assert caught.value.fixes == [policy_doc.SAFETY_FIX]


class TestRunScript:
    def _run(self, monkeypatch, stderr=b'', code=11):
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
                                    netname='VDD', mcu=None)
        return CliRunner().invoke(cmd, [])

    def test_refusal_line_goes_into_the_envelope(self, monkeypatch):
        line = {'policy_denied': {
            'error': "Refused set_voltage(5.0) on net 'VDD'", 'reason': 'safety_limit_exceeded',
            'net': 'VDD', 'limit_kind': 'max_voltage', 'limit': 3.6, 'requested': 5.0}}
        stderr = (b'Traceback (most recent call last):\n'
                  b'lager.safety.SafetyViolation: Refused\n' + json.dumps(line).encode() + b'\n')
        result = self._run(monkeypatch, stderr=stderr)
        assert result.exit_code == exit_codes.POLICY_DENIED
        envelope = _lines(result.stderr)[-1]['error']
        assert envelope['code'] == 'policy_denied'
        assert envelope['problem'] == "Refused set_voltage(5.0) on net 'VDD'"
        assert 'max_voltage: 3.6' in envelope['cause'] and 'requested: 5.0' in envelope['cause']

    def test_policy_line_keeps_the_policy_fix(self, monkeypatch):
        line = {'policy_denied': {'error': 'Refused set', 'reason': 'policy_denied',
                                  'rule': 'not_in_envelope', 'net': 'VDD'}}
        result = self._run(monkeypatch, stderr=json.dumps(line).encode() + b'\n')
        envelope = _lines(result.stderr)[-1]['error']
        assert envelope['fixes'] == [policy_doc.FIX]

    def test_exit_11_without_the_line(self, monkeypatch):
        result = self._run(monkeypatch, stderr=b'refused\n')
        assert result.exit_code == exit_codes.POLICY_DENIED
        assert _lines(result.stderr)[-1]['error']['problem'] == 'refused'


def test_lager_python_passes_11_through():
    from cli.core.utils import normalize_exit_code
    assert normalize_exit_code(11) == 11


def test_websocket_records_a_safety_refusal():
    from cli.commands.communication.websocket_client import UARTWebSocketClient
    client = UARTWebSocketClient.__new__(UARTWebSocketClient)
    client.policy_denied = None
    client.capture = False
    client.failure_shown = False
    try:
        client._on_error({'message': 'over', 'reason': 'safety_limit_exceeded'})
    except Exception:  # pylint: disable=broad-except
        pass
    assert client.policy_denied is not None
