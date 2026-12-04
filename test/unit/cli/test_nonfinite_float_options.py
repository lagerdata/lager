# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests: float options whose range check is written as two comparisons
must refuse ``nan`` (every comparison with nan is False, so it slips past)
and ``inf`` before anything reaches the box.

Covers ``lager ble scan --timeout``, ``lager arm move-by`` (--dx/--dy/--dz
and --timeout) and ``lager arm move --timeout``. The box resolvers and the HTTP helpers are patched, so
nothing resolves a real box, takes a lock, or opens a socket.
"""

from importlib import import_module
from types import SimpleNamespace
from unittest import mock

import pytest
from click.testing import CliRunner

ble_mod = import_module('cli.commands.communication.ble')
arm_mod = import_module('cli.commands.development.arm')

ARM_NET = {"name": "arm1", "role": "arm", "instrument": "Rotrix_Dexarm",
           "pin": "/dev/ttyACM0",
           "address": "USB0::0x0483::0x5740::ARM0001234::INSTR"}


@pytest.mark.parametrize('value', ['nan', 'inf', '-nan'])
def test_ble_scan_refuses_a_non_finite_timeout(value):
    with mock.patch.object(ble_mod, 'resolve_box_locked',
                           return_value='10.0.0.5') as locked, \
            mock.patch.object(ble_mod, '_post_ble') as post:
        result = CliRunner().invoke(
            ble_mod.ble, ['scan', '--timeout', value, '--box', 'DEMO'],
            obj=SimpleNamespace())
    assert result.exit_code == 2, result.output
    assert 'Timeout must be between' in result.output
    locked.assert_not_called()
    post.assert_not_called()


def test_ble_scan_still_accepts_a_finite_timeout():
    with mock.patch.object(ble_mod, 'resolve_box_locked',
                           return_value='10.0.0.5'), \
            mock.patch.object(ble_mod, '_post_ble',
                              return_value={'value': {'devices': []}}) as post:
        result = CliRunner().invoke(
            ble_mod.ble, ['scan', '--timeout', '2.5', '--box', 'DEMO'],
            obj=SimpleNamespace())
    assert result.exit_code == 0, result.output
    assert post.call_args.kwargs['timeout'] == 2.5


class TestArmMoveBy:
    def setup_method(self):
        mock.patch.object(arm_mod, 'resolve_box_locked',
                          return_value='10.0.0.5').start()
        mock.patch.object(arm_mod, 'resolve_box',
                          return_value='10.0.0.5').start()
        mock.patch.object(arm_mod, 'validate_net_exists',
                          return_value=ARM_NET).start()
        mock.patch.object(arm_mod, 'get_default_net', return_value=None).start()
        self.post = mock.patch.object(
            arm_mod, 'post_net_command', return_value={'message': 'ok'}).start()

    def teardown_method(self):
        mock.patch.stopall()

    def _invoke(self, extra):
        return CliRunner().invoke(
            arm_mod.arm, ['arm1', 'move-by', *extra, '--yes', '--box', 'DEMO'],
            obj=SimpleNamespace())

    @pytest.mark.parametrize('option', ['--dx', '--dy', '--dz', '--timeout'])
    @pytest.mark.parametrize('value', ['nan', 'inf', '-inf'])
    def test_a_non_finite_value_is_a_usage_error(self, option, value):
        result = self._invoke([option, value])
        assert result.exit_code == 2, result.output
        assert option in result.output
        self.post.assert_not_called()

    def test_finite_deltas_are_still_sent(self):
        result = self._invoke(['--dx', '1.5', '--dz', '-2'])
        assert result.exit_code == 0, result.output
        kwargs = self.post.call_args.kwargs
        assert (kwargs['dx'], kwargs['dy'], kwargs['dz']) == (1.5, 0.0, -2.0)

    def test_move_refuses_a_nan_timeout(self):
        result = CliRunner().invoke(
            arm_mod.arm, ['arm1', 'move', '--x', '0', '--y', '300', '--z', '0',
                          '--timeout', 'nan', '--yes', '--box', 'DEMO'],
            obj=SimpleNamespace())
        assert result.exit_code == 2, result.output
        assert '--timeout' in result.output
        self.post.assert_not_called()
