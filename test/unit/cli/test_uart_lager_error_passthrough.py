# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""A LagerError raised while starting a UART session reaches the user intact.

_setup_terminal raises an actionable LagerError ("needs a POSIX terminal",
with a fix) when termios is missing. connect_and_run's broad
``except Exception`` used to catch it and print only the headline, and
_connect_uart_http's broad handler would have reported it as
"WebSocket connection failed". Both now let a LagerError through.
"""

from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import MagicMock

import click
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))


def _modules():
    # Other tests in this suite re-import these modules; use the live copies.
    wsc = importlib.import_module('cli.commands.communication.websocket_client')
    uart_cmd = importlib.import_module('cli.commands.communication.uart')
    errors = importlib.import_module('cli.errors')
    return wsc, uart_cmd, errors


def test_connect_and_run_lets_the_termios_lager_error_through(monkeypatch):
    wsc, _uart_cmd, errors = _modules()
    monkeypatch.setattr(wsc, '_TERMIOS_IMPORT_FAILED', ImportError('no termios'))
    monkeypatch.setattr(wsc.sys.stdin, 'isatty', lambda: True, raising=False)
    client = wsc.UARTWebSocketClient('http://box:9000', 'uart1', {},
                                     interactive=True)
    client.sio = MagicMock()
    with pytest.raises(errors.LagerError) as info:
        client.connect_and_run()
    assert 'POSIX terminal' in info.value.problem
    assert any('WSL' in fix for fix in info.value.fixes)
    # It failed before connecting, so nothing was opened.
    client.sio.connect.assert_not_called()


def test_connect_uart_http_does_not_rewrite_a_lager_error(monkeypatch):
    wsc, uart_cmd, errors = _modules()
    calls = []

    def fake_connect(box_url, netname, overrides, box_label=None, expect_echo=True):
        calls.append(1)
        raise errors.LagerError('Interactive UART needs a POSIX terminal.',
                                fixes=['Run this from WSL, macOS, or Linux.'],
                                exit_code=9)

    monkeypatch.setattr(wsc, 'connect_uart_interactive', fake_connect)
    ctx = MagicMock()
    with pytest.raises(errors.LagerError) as info:
        uart_cmd._connect_uart_http(ctx, '1.2.3.4', 'uart1', {}, True)
    assert info.value.exit_code == 9
    assert len(calls) == 1  # not retried
    ctx.exit.assert_not_called()
    assert isinstance(info.value, click.ClickException)
