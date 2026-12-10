# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Box replies whose body is not a JSON object.

A proxy in front of the box can answer with an HTML page, and a box route can
answer with a JSON array or null. Each command below read such a body with a
bare ``resp.json().get(...)``, so a reply that was not a JSON object ended the
command with a Python traceback (AttributeError or ValueError) instead of the
command's own message. ``lager uart --sessions`` also took an HTML body or an
error status for an empty list and printed "No UART sessions are active".

Every site reads the body with ``cli.core.net_helpers.json_object``.
"""
import importlib
import os
import unittest
from unittest import mock

import click
import requests
from click.testing import CliRunner

# The packages re-export each command under its module's name, so
# ``from cli.commands.communication import uart`` gives the click command.
router_mod = importlib.import_module('cli.commands.communication.router')
uart_mod = importlib.import_module('cli.commands.communication.uart')
python_mod = importlib.import_module('cli.commands.development.python')


class FakeResp:
    def __init__(self, status_code, body=None, text=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else ''

    def json(self):
        if self._body is _NOT_JSON:
            raise ValueError('Expecting value: line 1 column 1 (char 0)')
        return self._body


_NOT_JSON = object()


class UartSessionsReplyTests(unittest.TestCase):
    """``lager uart --sessions``: a reply it cannot read is an error.

    An empty list here reads as "No UART sessions are active", which is
    false when the box did not say so.
    """

    def _run(self, resp, json_mode=False):
        @click.command()
        @click.pass_context
        def cmd(ctx):
            uart_mod.display_uart_sessions(ctx, '10.0.0.1')

        env = {'LAGER_OUTPUT': 'json' if json_mode else 'text'}
        with mock.patch.object(uart_mod.requests, 'get', return_value=resp), \
                mock.patch.dict(os.environ, env), \
                mock.patch('cli.gateway_auth.auth_headers_for_box', return_value={}), \
                mock.patch('cli.box_storage._check_gateway', side_effect=lambda r, _ip: r):
            return CliRunner().invoke(cmd, [])

    def _assert_error(self, result):
        self.assertNotIsInstance(result.exception, AttributeError, result.exc_info)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('did not return its UART sessions', result.output)
        self.assertNotIn('No UART sessions are active', result.output)

    def test_object_body_lists_sessions(self):
        result = self._run(FakeResp(200, {'sessions': [{'netname': 'u1'}]}))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('u1', result.output)

    def test_empty_list_is_no_sessions(self):
        result = self._run(FakeResp(200, {'sessions': []}))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('No UART sessions are active', result.output)

    def test_old_box_without_the_route(self):
        result = self._run(FakeResp(404, _NOT_JSON))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('does not report UART sessions', result.output)

    def test_array_body_is_an_error(self):
        self._assert_error(self._run(FakeResp(200, ['not', 'an', 'object'])))

    def test_html_body_is_an_error(self):
        self._assert_error(self._run(FakeResp(200, _NOT_JSON, text='<html>')))

    def test_non_list_sessions_is_an_error(self):
        self._assert_error(self._run(FakeResp(200, {'sessions': 'busy'})))

    def test_server_error_is_an_error(self):
        result = self._run(FakeResp(500, {'error': 'manager down', 'sessions': []}))
        self._assert_error(result)
        self.assertIn('HTTP 500: manager down', result.output)

    def test_json_mode_error_is_an_envelope_not_an_empty_list(self):
        for resp in (FakeResp(200, ['x']), FakeResp(502, _NOT_JSON)):
            result = self._run(resp, json_mode=True)
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertNotIn('"sessions"', result.output)
            self.assertIn('"error"', result.output)


class PythonContinueReplyTests(unittest.TestCase):
    def _run(self, resp):
        session = mock.Mock()
        session.continue_python.return_value = resp

        @click.command()
        @click.pass_context
        def cmd(ctx):
            python_mod._handle_continue(ctx, '10.0.0.1', 'proc1', session, 'box1')

        return CliRunner().invoke(cmd, [])

    def test_resumed_reply(self):
        result = self._run(FakeResp(200, {'resumed': True}))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('Resumed proc1', result.output)

    def test_not_resumed_reply(self):
        result = self._run(FakeResp(200, {'resumed': False}))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('No paused breakpoint found for proc1', result.output)

    def test_non_json_body_is_a_clear_error(self):
        result = self._run(FakeResp(200, _NOT_JSON, text='<html>oops</html>'))
        self.assertIsNone(result.exception if not isinstance(result.exception, SystemExit) else None,
                          result.exc_info)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('did not answer with a JSON object', result.output)

    def test_array_body_is_a_clear_error(self):
        result = self._run(FakeResp(200, ['x']))
        self.assertIsNone(result.exception if not isinstance(result.exception, SystemExit) else None,
                          result.exc_info)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('did not answer with a JSON object', result.output)


class PythonConsoleReplyTests(unittest.TestCase):
    """``lager python --console``: the breakpoint status reply."""

    def _run(self, resp):
        session = mock.Mock()
        session.breakpoint_status.return_value = resp

        @click.command()
        @click.pass_context
        def cmd(ctx):
            python_mod._handle_console(ctx, '10.0.0.1', 'proc1', session)

        with mock.patch.object(python_mod, '_proxy_console') as proxy:
            result = CliRunner().invoke(cmd, [])
        return result, proxy

    def test_paused_with_console_connects(self):
        result, proxy = self._run(FakeResp(200, {'paused': True, 'console_port': 5555}))
        self.assertEqual(result.exit_code, 0, result.output)
        proxy.assert_called_once()
        self.assertEqual(proxy.call_args.args[1:], ('10.0.0.1', 5555))

    def test_not_paused(self):
        result, proxy = self._run(FakeResp(200, {'paused': False}))
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('No script is paused', result.output)
        proxy.assert_not_called()

    def test_non_json_body_is_a_clear_error(self):
        result, proxy = self._run(FakeResp(200, _NOT_JSON, text='<html>oops</html>'))
        self.assertNotIsInstance(result.exception, ValueError, result.exc_info)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('did not answer with a JSON object', result.output)
        proxy.assert_not_called()

    def test_array_body_is_a_clear_error(self):
        result, proxy = self._run(FakeResp(200, ['x']))
        self.assertNotIsInstance(result.exception, AttributeError, result.exc_info)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('did not answer with a JSON object', result.output)
        proxy.assert_not_called()


class RouterAddNetReplyTests(unittest.TestCase):
    def _run(self, resp):
        with mock.patch.object(router_mod, 'resolve_box_locked', return_value='10.0.0.1'), \
                mock.patch.object(requests, 'put', return_value=resp), \
                mock.patch('cli.gateway_auth.auth_headers_for_box', return_value={}), \
                mock.patch('cli.box_storage._check_gateway', side_effect=lambda r, _ip: r):
            return CliRunner().invoke(
                router_mod.router, ['add-net', 'r1', '--address', '192.0.2.1'])

    def test_success(self):
        result = self._run(FakeResp(200, {}))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Net 'r1' (router) added", result.output)

    def test_error_with_object_body_shows_its_error(self):
        result = self._run(FakeResp(400, {'error': 'bad address'}))
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('Error: bad address', result.output)

    def test_error_with_array_body_shows_the_status(self):
        result = self._run(FakeResp(500, ['x']))
        self.assertNotIsInstance(result.exception, AttributeError, result.exc_info)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('Error: HTTP 500', result.output)


if __name__ == '__main__':
    unittest.main()
