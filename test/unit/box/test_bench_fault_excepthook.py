# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Bench faults on the box: the typed exceptions, exit 12, and the 502 reply.

* An uncaught ``LagerBackendError`` whose ``bench_fault`` is true ends a
  script that imported ``lager`` with exit 12, after its ``finally`` blocks,
  its atexit handlers and its non-daemon threads have run. Everything else,
  an ``AssertionError`` and an unknown net (``InvalidNetError``) included,
  still exits 1.
* The hierarchy keeps every old ``except``: ``DebugBackendError``, the USB hub
  errors and the debug net's failures are still ``RuntimeError``;
  ``InvalidNetError`` still carries the net name in ``args[0]``;
  ``DeviceError`` still carries its payload.
* ``/net/command`` adds a ``fault`` object to its 502s: ``bench_fault`` true
  with the net's instrument for an instrument failure, false (with the
  refusal's ``reason``) for a safety-limit refusal, and false for an
  instrument still getting ready. An unknown net
  keeps its old 500.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from unittest.mock import patch

import pytest
from flask import Flask

BOX_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box'))


def _run_script(tmp_path, body, env=None):
    script = tmp_path / 'script.py'
    script.write_text(textwrap.dedent(body))
    full_env = {k: v for k, v in os.environ.items()
                if k not in ('LAGER_PRESERVE_EXCEPTHOOK', 'LAGER_COMMAND_DATA',
                             'LAGER_HOST_MODULE_FOLDER')}
    full_env['PYTHONPATH'] = BOX_DIR + os.pathsep + full_env.get('PYTHONPATH', '')
    full_env.update(env or {})
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                          env=full_env, timeout=60, cwd=str(tmp_path))


class TestScriptExit:
    def test_bench_fault_exits_12_after_cleanup(self, tmp_path):
        result = _run_script(tmp_path, '''
            import atexit, threading, time
            import lager
            from lager.exceptions import SupplyBackendError

            atexit.register(lambda: print("ATEXIT", flush=True))

            def worker():
                time.sleep(0.2)
                print("THREAD", flush=True)

            threading.Thread(target=worker).start()
            try:
                raise SupplyBackendError("no reply", device="DP821", backend="visa")
            finally:
                print("FINALLY", flush=True)
        ''')
        assert result.returncode == 12, result.stdout + result.stderr
        out = result.stdout
        assert out.index('FINALLY') < out.index('THREAD') < out.index('ATEXIT')
        assert 'SupplyBackendError: [visa] Device \'DP821\': no reply' in out
        # No machine line outside a CLI box-script run.
        assert 'bench_fault' not in result.stderr

    def test_command_data_run_gets_the_fault_line(self, tmp_path):
        import json
        result = _run_script(tmp_path, '''
            import lager
            from lager.exceptions import SupplyBackendError
            raise SupplyBackendError("no reply", device="DP821", backend="visa")
        ''', env={'LAGER_COMMAND_DATA': '{}'})
        assert result.returncode == 12
        line = [l for l in result.stderr.splitlines() if l.startswith('{"bench_fault"')]
        assert len(line) == 1
        fault = json.loads(line[0])['bench_fault']
        assert fault == {'type': 'SupplyBackendError',
                         'error': "[visa] Device 'DP821': no reply",
                         'instrument': 'DP821', 'backend': 'visa'}

    @pytest.mark.parametrize('raise_line', [
        'assert 3.1 == 3.3, "rail low"',
        'raise ValueError("bad arg")',
        'from lager.nets.net import InvalidNetError; raise InvalidNetError("vbatt")',
        # A safety-limit refusal is not a bench fault either; it exits 11
        # (test_policy_refusal_exit.py).
    ])
    def test_everything_else_still_exits_1(self, tmp_path, raise_line):
        result = _run_script(tmp_path, f'''
            import lager
            {raise_line}
        ''')
        assert result.returncode == 1, result.stdout + result.stderr

    @pytest.mark.parametrize('raise_line', [
        'from lager.nets.device import DeviceError; raise DeviceError({"error": "no reply"})',
        'from lager.nets.device import ConnectionFailed; raise ConnectionFailed()',
        'raise lager.USBBackendError("hub gone")',
        'raise lager.DebugBackendError("probe gone")',
    ])
    def test_instrument_and_probe_errors_exit_12(self, tmp_path, raise_line):
        result = _run_script(tmp_path, f'''
            import lager
            {raise_line}
        ''')
        assert result.returncode == 12, result.stdout + result.stderr

    def test_preserve_excepthook_opts_out(self, tmp_path):
        result = _run_script(tmp_path, '''
            import lager
            raise lager.SupplyBackendError("no reply")
        ''', env={'LAGER_PRESERVE_EXCEPTHOOK': '1'})
        assert result.returncode == 1

    def test_caught_fault_exits_normally(self, tmp_path):
        result = _run_script(tmp_path, '''
            import lager
            try:
                raise lager.SupplyBackendError("no reply")
            except lager.LagerBackendError:
                pass
        ''')
        assert result.returncode == 0


class TestHierarchy:
    def test_exports(self):
        import lager
        from lager import exceptions
        for name in ('LagerBackendError', 'DebugBackendError', 'SupplyBackendError',
                     'HsmBackendError', 'is_bench_fault'):
            assert name in lager.__all__ and hasattr(lager, name)
        assert lager.LagerBackendError is exceptions.LagerBackendError
        # The USB hub's own classes keep their top-level names.
        from lager.automation.usb_hub import usb_net
        assert lager.DeviceNotFoundError is usb_net.DeviceNotFoundError
        assert lager.USBBackendError is usb_net.USBBackendError

    def test_old_bases_kept(self):
        import lager
        assert issubclass(lager.DebugBackendError, RuntimeError)
        assert issubclass(lager.USBBackendError, RuntimeError)
        assert issubclass(lager.USBBackendError, lager.LagerBackendError)
        err = lager.DeviceNotFoundError('m', classification='hub-absent')
        assert err.args == ('m',) and err.classification == 'hub-absent'

    def test_invalid_net_error(self):
        import lager
        from lager.nets.net import InvalidNetError
        err = InvalidNetError('vbatt')
        assert err.args[0] == 'vbatt'
        assert str(err) == 'Invalid Net: vbatt'
        assert isinstance(err, lager.LagerBackendError)
        assert err.bench_fault is False
        assert not lager.is_bench_fault(err)

    def test_device_error(self):
        from lager.nets.device import ConnectionFailed, DeviceError
        payload = {'error': 'no reply', 'details': 'tb'}
        err = DeviceError(payload)
        assert err.args == (payload,) and err.payload is payload
        assert str(err) == 'no reply' and err.details == 'tb'
        assert err.bench_fault is True
        assert DeviceError({'error': 'x', 'reason': 'safety_rate_limit_exceeded'}).bench_fault is False
        assert str(ConnectionFailed()) == 'hardware service did not respond'
        assert ConnectionFailed().bench_fault is True

    def test_probe_debug_error_is_a_bench_fault(self):
        import lager
        from lager.debug.api import DebugError, JLinkNotRunning, JLinkStartError
        # Every constructor shape these are raised with still works.
        assert JLinkNotRunning().args == ()
        assert DebugError('a', 'b').args == ('a', 'b')
        start = JLinkStartError(b'out', b'probe not found', '/tmp/jl.log')
        assert str(start) == 'probe not found' and start.logfile == '/tmp/jl.log'
        assert isinstance(start, lager.LagerBackendError)
        assert lager.is_bench_fault(JLinkNotRunning('gone'))
        # Not a RuntimeError: _self_heal's `except DebugError` retry and every
        # `except RuntimeError` keep catching what they caught before.
        assert not issubclass(DebugError, RuntimeError)

    def test_null_debug_raises_typed_runtime_error(self):
        from lager.exceptions import DebugBackendError
        from lager.nets.debug_net import _NullDebug
        with pytest.raises(RuntimeError) as exc:
            _NullDebug('swd').flash()
        assert isinstance(exc.value, DebugBackendError)


# ---------------------------------------------------------------------------
# /net/command's fault object
# ---------------------------------------------------------------------------

_SAVED = [{'name': 'vbat', 'role': 'power-supply', 'instrument': 'Rigol_DP821',
           'address': 'USB0::0x1AB1::0x0E11::DP8X::INSTR'}]


@pytest.fixture
def post():
    from lager.http_handlers import net_command
    app = Flask(__name__)
    net_command.register_net_command_routes(app)
    client = app.test_client()

    def _post(exc):
        def handler(netname, role, action, params):
            raise exc
        with patch.object(net_command, '_resolve_role', return_value='power-supply'), \
                patch.dict(net_command.ROLE_ACTIONS, {'power-supply': handler}), \
                patch('lager.nets.net.Net.get_local_nets', return_value=_SAVED):
            resp = client.post('/net/command', json={'netname': 'vbat', 'action': 'voltage'})
        return resp.status_code, resp.get_json()

    return _post


class TestNetCommandFault:
    def test_device_error_names_the_instrument(self, post):
        from lager.nets.device import DeviceError
        status, body = post(DeviceError({'error': 'no reply'}))
        assert status == 502
        assert body['error'] == 'Hardware error: no reply'
        assert body['fault'] == {'bench_fault': True, 'net': 'vbat', 'role': 'power-supply',
                                 'instrument': 'Rigol_DP821',
                                 'address': 'USB0::0x1AB1::0x0E11::DP8X::INSTR'}

    def test_backend_error(self, post):
        from lager.exceptions import SupplyBackendError
        status, body = post(SupplyBackendError('no reply'))
        assert status == 502 and body['fault']['bench_fault'] is True

    def test_connection_failed(self, post):
        from lager.nets.device import ConnectionFailed
        status, body = post(ConnectionFailed())
        assert status == 502 and body['fault']['bench_fault'] is True

    def test_safety_refusal_is_not_a_bench_fault(self, post):
        from lager.nets.device import DeviceError
        status, body = post(DeviceError({'error': 'over', 'reason': 'safety_limit_exceeded'}))
        assert status == 502
        # The reason rides along so the CLI exits 11 (policy_denied).
        assert body['fault'] == {'bench_fault': False, 'net': 'vbat', 'role': 'power-supply',
                                 'reason': 'safety_limit_exceeded'}

    def test_unknown_net_keeps_its_old_500(self, post):
        from lager.nets.net import InvalidNetError
        status, body = post(InvalidNetError('vbatt'))
        assert status == 500
        assert body == {'success': False, 'error': 'Invalid Net: vbatt'}


class TestFaultBody:
    def test_names_the_instrument(self):
        from lager.http_handlers.bench_fault import fault_body
        with patch('lager.nets.net.Net.get_local_nets', return_value=_SAVED):
            assert fault_body('vbat', 'power-supply', True) == {
                'bench_fault': True, 'net': 'vbat', 'role': 'power-supply',
                'instrument': 'Rigol_DP821',
                'address': 'USB0::0x1AB1::0x0E11::DP8X::INSTR'}

    def test_lookup_failure_still_answers(self):
        from lager.http_handlers.bench_fault import fault_body
        with patch('lager.nets.net.Net.get_local_nets', side_effect=OSError('gone')):
            assert fault_body('vbat', 'power-supply', True) == {
                'bench_fault': True, 'net': 'vbat', 'role': 'power-supply'}

    def test_not_a_bench_fault_names_nothing_more(self):
        from lager.http_handlers.bench_fault import fault_body
        assert fault_body('vbat', 'battery', False) == {
            'bench_fault': False, 'net': 'vbat', 'role': 'battery'}
