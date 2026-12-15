#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the Tier-1 net CLI migration to the box HTTP API (:9000).

Tier-1 instrument/IO net commands (adc, dac, gpi, gpo, thermocouple, eload,
spi, i2c, watt, energy) now drive the box exclusively over
``POST :9000/net/command`` via ``cli.core.net_helpers.post_net_command`` — the
legacy :5000 ``lager python`` script-upload path was removed. These tests:

  * exercise the shared ``post_net_command`` / ``fetch_nets`` HTTP helpers with
    ``requests`` mocked (success, hardware error, unreachable, 501);
  * assert each simple Tier-1 command dispatches the right action/role; and
  * guard against regressions by asserting the Tier-1 command modules no longer
    import the :5000 exec helpers.
"""

from __future__ import annotations

import importlib
from contextlib import ExitStack
import json
import os
import sys
from unittest.mock import patch

import pytest
import requests
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

net_helpers = importlib.import_module("cli.core.net_helpers")


class _Obj:
    """Settable stand-in for the LagerContext."""


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


# --------------------------------------------------------------------------- #
# post_net_command                                                            #
# --------------------------------------------------------------------------- #

class TestPostNetCommand:

    def test_success_posts_to_9000_net_command(self):
        captured = {}

        def fake_post(url, json=None, timeout=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["timeout"] = timeout
            return _Resp(200, {"success": True, "message": "HIGH (1)", "value": 1})

        with patch("requests.post", fake_post):
            result = net_helpers.post_net_command(
                None, "1.2.3.4", "gpi1", "input", role="gpio", quiet=True)

        assert captured["url"] == "http://1.2.3.4:9000/net/command"
        assert captured["json"] == {
            "netname": "gpi1", "action": "input", "params": {}, "role": "gpio"}
        assert captured["timeout"] == net_helpers._NET_HTTP_TIMEOUT
        assert result["value"] == 1

    def test_a_box_warning_is_printed_even_when_the_caller_is_quiet(self, capsys):
        """#515 item 1: quiet=True is where a clamp warning matters most.

        `lager spi`, `lager dac` and `lager gpi` all pass quiet=True and
        format their own output. Gating the warning on quiet would suppress it
        in exactly the commands a clamped clock affects. It goes to stderr, so
        it never contaminates a value another command is parsing.
        """
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(200, {"success": True, "message": "SPI configured",
                               "warnings": ["clock clamped to 71400 Hz"]})

        with patch("requests.post", fake_post):
            net_helpers.post_net_command(
                None, "1.2.3.4", "spi1", "config", role="spi", quiet=True)

        captured = capsys.readouterr()
        assert "clock clamped to 71400 Hz" in captured.err
        assert "[OK]" not in captured.out

    def test_a_response_with_no_warnings_prints_nothing_extra(self, capsys):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(200, {"success": True, "message": "SPI configured"})

        with patch("requests.post", fake_post):
            net_helpers.post_net_command(
                None, "1.2.3.4", "spi1", "config", role="spi", quiet=True)

        assert capsys.readouterr().err == ""

    def test_http_timeout_forwarded_to_requests(self):
        # Regression: long-running actions (energy/watt windows, gpi wait) widen
        # the client timeout; post_net_command must actually pass it through.
        captured = {}

        def fake_post(url, json=None, timeout=None, headers=None):
            captured["timeout"] = timeout
            return _Resp(200, {"success": True, "message": "ok"})

        with patch("requests.post", fake_post):
            net_helpers.post_net_command(
                None, "1.2.3.4", "energy1", "read_energy",
                role="energy-analyzer", quiet=True, http_timeout=130.0,
                duration=100.0)
        assert captured["timeout"] == 130.0

    def test_http_timeout_none_disables_client_timeout(self):
        # gpi --wait-for with no --timeout waits indefinitely (old behavior).
        captured = {"timeout": "unset"}

        def fake_post(url, json=None, timeout=None, headers=None):
            captured["timeout"] = timeout
            return _Resp(200, {"success": True, "message": "ok"})

        with patch("requests.post", fake_post):
            net_helpers.post_net_command(
                None, "1.2.3.4", "gpi1", "wait_for_level", role="gpio",
                quiet=True, http_timeout=None, level="high")
        assert captured["timeout"] is None

    def test_params_forwarded_under_params_key(self):
        captured = {}

        def fake_post(url, json=None, timeout=None, headers=None):
            captured["json"] = json
            return _Resp(200, {"success": True, "message": "ok"})

        with patch("requests.post", fake_post):
            net_helpers.post_net_command(
                None, "1.2.3.4", "dac1", "set", role="dac", quiet=True, value=1.5)

        assert captured["json"]["params"] == {"value": 1.5}

    def test_hardware_error_exits_nonzero(self):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(502, {"success": False, "error": "Hardware error: busy"})

        with patch("requests.post", fake_post):
            with pytest.raises(SystemExit):
                net_helpers.post_net_command(None, "1.2.3.4", "adc1", "read", role="adc")

    def test_unreachable_box_exits_nonzero(self):
        def fake_post(url, json=None, timeout=None, headers=None):
            raise requests.ConnectionError()

        with patch("requests.post", fake_post):
            with pytest.raises(SystemExit):
                net_helpers.post_net_command(None, "1.2.3.4", "adc1", "read", role="adc")

    def test_501_unsupported_role_exits_nonzero(self):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(501, {"success": False, "error": "Role 'x' not supported"})

        with patch("requests.post", fake_post):
            with pytest.raises(SystemExit):
                net_helpers.post_net_command(None, "1.2.3.4", "scope1", "read")


# --------------------------------------------------------------------------- #
# post_net_command failures: exit code + JSON envelope                        #
# --------------------------------------------------------------------------- #

class TestPostNetCommandFailures:
    """Every failure names itself by exit code, and in JSON output mode it is
    the one-line error envelope on stderr (an agent parses it, not prose)."""

    @pytest.fixture
    def json_mode(self):
        from cli import output
        output.set_mode("json")
        yield
        output.reset_mode()

    @staticmethod
    def _fail(fake_post, capsys):
        with patch("requests.post", fake_post):
            with pytest.raises(SystemExit) as exc:
                net_helpers.post_net_command(None, "1.2.3.4", "adc1", "read", role="adc")
        out, err = capsys.readouterr()
        return exc.value.code, out, err

    @staticmethod
    def _envelope(err):
        lines = [line for line in err.splitlines() if line.strip()]
        assert len(lines) == 1, err
        return json.loads(lines[0])["error"]

    @pytest.mark.parametrize("status, exit_code, code", [
        (404, 3, "not_found"),
        (400, 2, "usage"),
        (501, 9, "not_supported"),
        (504, 5, "timeout"),
        (502, 1, "failure"),
        (500, 1, "failure"),
        (409, 1, "failure"),
        (503, 1, "failure"),
        (200, 1, "failure"),  # success: false on a 200 (a cross-role conflict)
    ])
    def test_box_status_maps_to_exit_code_and_envelope(self, json_mode, capsys,
                                                       status, exit_code, code):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(status, {"success": False, "error": "Hardware error: stream read CRC mismatch"})

        got, out, err = self._fail(fake_post, capsys)
        assert got == exit_code
        assert out == ""
        env = self._envelope(err)
        assert env["code"] == code
        assert env["exit_code"] == exit_code
        assert "stream read CRC mismatch" in env["problem"]

    def test_501_envelope_says_to_update_the_box(self, json_mode, capsys):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(501, {"success": False, "error": "Role 'x' is not supported"})

        _, _, err = self._fail(fake_post, capsys)
        env = self._envelope(err)
        assert "update the box" in env["problem"]
        assert env["fixes"] == ["lager update --box 1.2.3.4"]

    @pytest.mark.parametrize("exc, exit_code, code", [
        (requests.ConnectionError(), 4, "unreachable"),
        (requests.ConnectTimeout(), 4, "unreachable"),
        (requests.ReadTimeout(), 5, "timeout"),
        (requests.TooManyRedirects(), 4, "unreachable"),
    ])
    def test_request_failure_maps_to_exit_code(self, json_mode, capsys, exc, exit_code, code):
        def fake_post(url, json=None, timeout=None, headers=None):
            raise exc

        got, _, err = self._fail(fake_post, capsys)
        assert got == exit_code
        assert self._envelope(err)["code"] == code

    def test_non_json_response_is_a_failure_envelope(self, json_mode, capsys):
        class _NotJson(_Resp):
            def json(self):
                raise ValueError("no json")

        def fake_post(url, json=None, timeout=None, headers=None):
            return _NotJson(502)

        got, _, err = self._fail(fake_post, capsys)
        assert got == 1
        assert "non-JSON response (HTTP 502)" in self._envelope(err)["problem"]

    def test_non_object_json_is_a_failure_envelope(self, json_mode, capsys):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(502, ["not", "an", "object"])

        got, _, err = self._fail(fake_post, capsys)
        assert got == 1
        assert "unexpected response" in self._envelope(err)["problem"]

    def test_text_mode_keeps_the_error_line(self, capsys):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(404, {"success": False, "error": "Net 'adc9' not found"})

        got, out, err = self._fail(fake_post, capsys)
        assert got == 3
        assert out == ""
        assert "Error: Net 'adc9' not found" in err
        assert not err.lstrip().startswith("{")

    def test_a_broad_except_in_the_caller_does_not_swallow_it(self, json_mode, capsys):
        # die() raises SystemExit (a BaseException), so a command body that
        # wraps the call in `except Exception` still exits with the code.
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(404, {"success": False, "error": "Net 'adc9' not found"})

        with patch("requests.post", fake_post):
            with pytest.raises(SystemExit) as exc:
                try:
                    net_helpers.post_net_command(None, "1.2.3.4", "adc9", "read")
                except Exception:  # noqa: BLE001 -- the point of the test
                    pytest.fail("the failure was swallowed")
        assert exc.value.code == 3


# --------------------------------------------------------------------------- #
# fetch_nets                                                                  #
# --------------------------------------------------------------------------- #

class TestFetchNets:

    def _run(self, get_impl):
        with patch("requests.get", get_impl):
            return net_helpers.fetch_nets("1.2.3.4")

    def test_bare_array_from_nets_list(self):
        nets = [{"name": "a", "role": "adc"}]

        def get(url, timeout=None, headers=None):
            assert url.endswith(":9000/nets/list")
            return _Resp(200, nets)

        assert self._run(get) == nets

    def test_dict_shape_from_nets_list(self):
        def get(url, timeout=None, headers=None):
            return _Resp(200, {"nets": [{"name": "b", "role": "dac"}]})

        assert self._run(get) == [{"name": "b", "role": "dac"}]

    def test_falls_back_to_uart_nets_list(self):
        def get(url, timeout=None, headers=None):
            if url.endswith("/uart/nets/list"):
                return _Resp(200, {"nets": [{"name": "c", "role": "gpio"}]})
            return _Resp(404, {})

        assert self._run(get) == [{"name": "c", "role": "gpio"}]

    def test_unreachable_returns_empty(self):
        def get(url, timeout=None, headers=None):
            raise requests.RequestException()

        assert self._run(get) == []


# --------------------------------------------------------------------------- #
# Simple Tier-1 commands dispatch via post_net_command                        #
# --------------------------------------------------------------------------- #

# The auto-lock work renamed the resolver these commands call and changed its
# signature: `resolve_box(ctx, box)` -> `resolve_box_locked(ctx, box, action)`.
# Modules differ in what they kept importable afterwards -- `solar` dropped
# `resolve_and_validate_box` entirely, most kept `resolve_box` beside the new
# name -- so a fixed list of names is wrong for some module either way.
#
# Patching a name a module no longer CALLS is a silent no-op: the real resolver
# runs, reaches the network, and the test fails with "No box named 'b'", which
# points nowhere near the rename. Patch every resolver the module actually
# defines, and fail loudly when it defines none, so the next rename is a clear
# error here rather than a puzzle in some unrelated assertion.
_RESOLVER_NAMES = ("resolve_box", "resolve_box_locked", "resolve_and_validate_box")


def _resolver_patchers(mod, ip="1.2.3.4"):
    """patch.object entries for every resolver symbol `mod` defines."""
    found = [n for n in _RESOLVER_NAMES if hasattr(mod, n)]
    assert found, (
        f"{mod.__name__} defines none of {_RESOLVER_NAMES}; the box resolver "
        "was renamed again and this helper needs the new name"
    )
    return [patch.object(mod, n, lambda *a, **k: ip) for n in found]


def _invoke_simple(module_name, command_attr, argv, patch_extra=None,
                   mock_value=1):
    """Invoke a standalone Tier-1 command with the box boundary mocked.

    Returns the list of post_net_command calls (each a dict of kwargs).
    """
    mod = importlib.import_module(module_name)
    calls: list[dict] = []

    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout="default", **params):
        calls.append({"netname": netname, "action": action, "role": role,
                      "quiet": quiet, "http_timeout": http_timeout,
                      "params": params})
        return {"success": True, "value": mock_value, "message": "ok"}

    patchers = {
        "post_net_command": fake_post,
        "resolve_box": lambda *a, **k: "1.2.3.4",
        "resolve_box_locked": lambda *a, **k: "1.2.3.4",
        "resolve_and_validate_box": lambda *a, **k: "1.2.3.4",
        "validate_net_exists": lambda ctx, ip, name, role: {"name": name},
        "get_default_net": lambda ctx, t: None,
    }
    if patch_extra:
        patchers.update(patch_extra)

    applied = [patch.object(mod, k, v) for k, v in patchers.items()
               if hasattr(mod, k)]
    for p in applied:
        p.start()
    try:
        result = CliRunner().invoke(
            getattr(mod, command_attr), argv, obj=_Obj(),
            catch_exceptions=False)
    finally:
        for p in applied:
            p.stop()
    assert result.exit_code == 0, result.output
    return calls


class TestSimpleCommandDispatch:

    def test_adc_read(self):
        calls = _invoke_simple("cli.commands.measurement.adc", "adc",
                               ["NET1", "--box", "b"])
        assert calls == [{"netname": "NET1", "action": "read", "role": "adc",
                          "quiet": True, "http_timeout": "default",
                          "params": {}}]

    def test_dac_read(self):
        calls = _invoke_simple("cli.commands.measurement.dac", "dac",
                               ["NET1", "--box", "b"])
        assert calls[0]["action"] == "read"
        assert calls[0]["role"] == "dac"

    def test_dac_set(self):
        calls = _invoke_simple("cli.commands.measurement.dac", "dac",
                               ["NET1", "3.3", "--box", "b"])
        assert calls[0]["action"] == "set"
        assert calls[0]["params"]["value"] == 3.3

    def test_gpi_input(self):
        calls = _invoke_simple("cli.commands.measurement.gpi", "gpi",
                               ["NET1", "--box", "b"])
        assert calls[0]["action"] == "input"
        assert calls[0]["role"] == "gpio"

    def test_gpi_wait_for(self):
        calls = _invoke_simple("cli.commands.measurement.gpi", "gpi",
                               ["NET1", "--wait-for", "high", "--box", "b"])
        assert calls[0]["action"] == "wait_for_level"
        assert calls[0]["params"]["level"] == "high"
        # No --timeout -> wait indefinitely; the client timeout must be off.
        assert calls[0]["http_timeout"] is None

    def test_gpi_wait_for_with_timeout_widens_client_budget(self):
        # Regression: the HTTP budget must exceed the device-side wait, else a
        # healthy wait longer than ~10s dies with ReadTimeout on the client.
        calls = _invoke_simple(
            "cli.commands.measurement.gpi", "gpi",
            ["NET1", "--wait-for", "high", "--timeout", "60", "--box", "b"])
        assert calls[0]["params"]["timeout"] == 60.0
        assert calls[0]["http_timeout"] == 80.0

    def test_gpi_wait_for_with_zero_timeout_checks_once(self):
        # --timeout 0 is a valid wait: the box checks the level once.
        calls = _invoke_simple(
            "cli.commands.measurement.gpi", "gpi",
            ["NET1", "--wait-for", "high", "--timeout", "0", "--box", "b"])
        assert calls[0]["params"]["timeout"] == 0.0
        assert calls[0]["http_timeout"] == 20.0

    @pytest.mark.parametrize("timeout", ["-0.5", "-20", "-30", "nan", "inf"])
    def test_gpi_wait_for_refuses_a_negative_or_non_finite_timeout(self, timeout):
        # The client budget is --timeout + 20 s, so --timeout -20 or below
        # made requests raise a bare ValueError (a traceback, not an error
        # message), and nan or inf left the budget unbounded. Refuse them as
        # a usage error.
        mod = importlib.import_module("cli.commands.measurement.gpi")
        with patch.object(mod, "post_net_command") as post, \
             patch.object(mod, "resolve_box_locked", lambda *a, **k: "1.2.3.4"), \
             patch.object(mod, "validate_net_exists",
                          lambda ctx, ip, name, role: {"name": name}), \
             patch.object(mod, "get_default_net", lambda ctx, t: None):
            result = CliRunner().invoke(
                mod.gpi, ["NET1", "--wait-for", "high", "--timeout", timeout,
                          "--box", "b"], obj=_Obj())
        assert result.exit_code == 2, result.output
        assert "--timeout" in result.output
        post.assert_not_called()

    @pytest.mark.parametrize("option,value", [
        ("--poll-interval", "-0.5"),
        ("--scan-rate", "0"),
        ("--scan-rate", "-100"),
        ("--scans-per-read", "0"),
        ("--scans-per-read", "-1"),
    ])
    def test_gpi_wait_for_refuses_a_non_positive_wait_option(self, option, value):
        # A negative --poll-interval reached the box's polling loop, where
        # time.sleep() raised ValueError once the first poll missed the level;
        # a stream rate or batch size of zero or below is never valid. Refuse
        # them as a usage error before any request.
        mod = importlib.import_module("cli.commands.measurement.gpi")
        with patch.object(mod, "post_net_command") as post, \
             patch.object(mod, "resolve_box_locked", lambda *a, **k: "1.2.3.4"), \
             patch.object(mod, "validate_net_exists",
                          lambda ctx, ip, name, role: {"name": name}), \
             patch.object(mod, "get_default_net", lambda ctx, t: None):
            result = CliRunner().invoke(
                mod.gpi, ["NET1", "--wait-for", "high", option, value,
                          "--box", "b"], obj=_Obj())
        assert result.exit_code == 2, result.output
        assert option in result.output
        post.assert_not_called()

    def test_gpi_wait_for_passes_zero_poll_interval_and_positive_stream_options(self):
        calls = _invoke_simple(
            "cli.commands.measurement.gpi", "gpi",
            ["NET1", "--wait-for", "low", "--poll-interval", "0",
             "--scan-rate", "1000", "--scans-per-read", "1", "--box", "b"])
        params = calls[0]["params"]
        assert params["poll_interval"] == 0.0
        assert params["scan_rate"] == 1000
        assert params["scans_per_read"] == 1

    def test_gpo_output(self):
        calls = _invoke_simple("cli.commands.measurement.gpo", "gpo",
                               ["NET1", "high", "--box", "b"])
        assert calls[0]["action"] == "output"
        assert calls[0]["params"]["level"] == "high"

    def test_thermocouple_read(self):
        calls = _invoke_simple("cli.commands.measurement.thermocouple",
                               "thermocouple", ["NET1", "--box", "b"])
        assert calls[0]["action"] == "read"
        assert calls[0]["role"] == "thermocouple"
        assert calls[0]["quiet"] is True


# --------------------------------------------------------------------------- #
# Role-specific CLI output (quiet=True + local formatting)                    #
# --------------------------------------------------------------------------- #

def _invoke_output(module_name, command_attr, argv, *, value, patch_extra=None):
    """Invoke a Tier-1 command and return (CliResult, calls) with a canned value."""
    mod = importlib.import_module(module_name)
    calls: list[dict] = []

    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout="default", **params):
        calls.append({"netname": netname, "action": action, "role": role,
                      "quiet": quiet, "http_timeout": http_timeout,
                      "params": params})
        return {"success": True, "value": value, "message": "ok"}

    patchers = {
        "post_net_command": fake_post,
        "resolve_box": lambda *a, **k: "1.2.3.4",
        "resolve_box_locked": lambda *a, **k: "1.2.3.4",
        "resolve_and_validate_box": lambda *a, **k: "1.2.3.4",
        "validate_net_exists": lambda ctx, ip, name, role: {"name": name},
        "get_default_net": lambda ctx, t: None,
    }
    if patch_extra:
        patchers.update(patch_extra)

    applied = [patch.object(mod, k, v) for k, v in patchers.items()
               if hasattr(mod, k)]
    for p in applied:
        p.start()
    try:
        result = CliRunner().invoke(
            getattr(mod, command_attr), argv, obj=_Obj(),
            catch_exceptions=False)
    finally:
        for p in applied:
            p.stop()
    assert result.exit_code == 0, result.output
    return result, calls


_ELOAD_STATE = {
    "mode": "CC",
    "input_enabled": True,
    "measured_voltage": 3.300,
    "measured_current": 0.500,
    "measured_power": 1.650,
    "current_setting": 0.500,
}


def _invoke_eload(argv, *, value, message="ok", net={"name": "NET1"},
                  input=None, exit_code=0):
    mod = importlib.import_module("cli.commands.power.eload")
    calls: list[dict] = []

    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout="default", **params):
        calls.append({"netname": netname, "action": action, "role": role,
                      "quiet": quiet, "params": params})
        return {"success": True, "value": value, "message": message}

    with ExitStack() as stack:
        for _p in _resolver_patchers(mod):
            stack.enter_context(_p)
        stack.enter_context(patch.object(mod, "post_net_command", fake_post))
        stack.enter_context(patch.object(mod, "require_netname", lambda ctx, role: "NET1"))
        stack.enter_context(patch.object(mod, "display_nets", lambda *a, **k: None))
        stack.enter_context(patch.object(mod, "get_default_net", lambda ctx, t: None))
        stack.enter_context(patch.object(mod, "validate_net_exists", lambda *a, **k: net))
        result = CliRunner().invoke(mod.eload, argv, obj=_Obj(), input=input,
                                    catch_exceptions=False)
    assert result.exit_code == exit_code, result.output
    return result, calls


class TestRoleSpecificOutput:

    def test_adc_prints_role_label(self):
        result, calls = _invoke_output(
            "cli.commands.measurement.adc", "adc",
            ["NET1", "--box", "b"], value=1.234567)
        assert calls[0]["quiet"] is True
        assert "ADC 'NET1': 1.234567 V" in result.output

    def test_adc_json(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.adc", "adc",
            ["NET1", "--json", "--box", "b"], value=1.234567)
        assert json.loads(result.output) == {
            "netname": "NET1", "voltage": 1.234567}

    def test_dac_read_prints_role_label(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.dac", "dac",
            ["NET1", "--box", "b"], value=3.3)
        assert "DAC 'NET1': 3.300000 V" in result.output

    def test_dac_set_prints_role_label(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.dac", "dac",
            ["NET1", "3.3", "--box", "b"], value=3.3)
        assert "DAC 'NET1' set to 3.300000 V" in result.output

    def test_gpi_input_prints_level(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.gpi", "gpi",
            ["NET1", "--box", "b"], value=1)
        assert "GPIO 'NET1': HIGH (1)" in result.output

    def test_gpi_wait_for_prints_elapsed(self):
        result, calls = _invoke_output(
            "cli.commands.measurement.gpi", "gpi",
            ["NET1", "--wait-for", "high", "--box", "b"], value=0.25)
        assert calls[0]["quiet"] is True
        assert "GPIO 'NET1' reached level high in 0.2500s" in result.output

    def test_gpo_set_prints_level(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.gpo", "gpo",
            ["NET1", "high", "--box", "b"], value=1)
        assert "GPIO 'NET1' set to HIGH" in result.output

    def test_gpo_toggle_prints_toggled(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.gpo", "gpo",
            ["NET1", "toggle", "--box", "b"], value=0)
        assert "GPIO 'NET1' toggled to LOW" in result.output

    def test_gpo_hold_json_stdout_is_one_json_object(self):
        # The --hold note goes to stderr, so --json stdout stays parseable.
        result, _ = _invoke_output(
            "cli.commands.measurement.gpo", "gpo",
            ["NET1", "high", "--hold", "--json", "--box", "b"], value=1)
        assert json.loads(result.stdout) == {
            "netname": "NET1", "value": 1, "level": "HIGH", "toggled": False}
        assert "--hold" in result.stderr

    def test_thermocouple_prints_temperature(self):
        result, _ = _invoke_output(
            "cli.commands.measurement.thermocouple", "thermocouple",
            ["NET1", "--box", "b"], value=25.3)
        assert "Temperature: 25.3˚C" in result.output

    def test_eload_cc_set_prints_mode_and_value(self):
        result, calls = _invoke_eload(
            ["NET1", "cc", "0.5", "--box", "b"], value=0.5)
        assert calls[0]["quiet"] is True
        assert "Mode: CC" in result.output
        assert "Current: 0.5 A" in result.output

    def test_eload_state_prints_multiline_block(self):
        result, _ = _invoke_eload(
            ["NET1", "state", "--box", "b"], value=_ELOAD_STATE)
        for token in ("Electronic Load State:", "Mode: CC", "Input: Enabled",
                      "Measured Voltage:", "Measured Current:",
                      "Current Setting:"):
            assert token in result.output

    def test_eload_state_json(self):
        result, _ = _invoke_eload(
            ["NET1", "state", "--json", "--box", "b"], value=_ELOAD_STATE)
        data = json.loads(result.output)
        assert data["netname"] == "NET1"
        assert data["mode"] == "CC"
        assert data["current_setting"] == 0.5

    def test_eload_state_prints_von_and_protection_when_reported(self):
        state = dict(_ELOAD_STATE, von=0.0, von_latch=True, protection=["OV"])
        result, _ = _invoke_eload(["NET1", "state", "--box", "b"], value=state)
        assert "Von: 0.000 V" in result.output
        assert "Protection: OV" in result.output

    def test_eload_state_prints_the_setting_in_a_plus_cv_mode(self):
        state = dict(_ELOAD_STATE, mode="CCCV")
        result, _ = _invoke_eload(["NET1", "state", "--box", "b"], value=state)
        assert "Current Setting: 0.500 A" in result.output

    def test_eload_state_omits_von_and_protection_for_a_dl3021(self):
        result, _ = _invoke_eload(["NET1", "state", "--box", "b"], value=_ELOAD_STATE)
        assert "Von:" not in result.output
        assert "Protection:" not in result.output

    @pytest.mark.parametrize("action", ["enable", "disable"])
    def test_eload_input_switch_with_yes(self, action):
        result, calls = _invoke_eload(
            ["NET1", action, "--yes", "--box", "b"], value=None,
            message=f"Input {action}d")
        assert calls == [{"netname": "NET1", "action": action, "role": "eload",
                          "quiet": True, "params": {}}]
        assert f"Input {action}d" in result.output

    def test_eload_enable_json(self):
        result, _ = _invoke_eload(
            ["NET1", "enable", "--yes", "--json", "--box", "b"], value=None)
        assert json.loads(result.stdout) == {
            "netname": "NET1", "action": "enable", "input_enabled": True}

    def test_eload_enable_asks_first(self):
        result, calls = _invoke_eload(
            ["NET1", "enable", "--box", "b"], value=None, input="y\n")
        assert "Enable the load input?" in result.output
        assert [c["action"] for c in calls] == ["enable"]

    def test_eload_enable_declined_sends_nothing(self):
        _, calls = _invoke_eload(
            ["NET1", "enable", "--box", "b"], value=None, input="n\n",
            exit_code=7)
        assert calls == []

    def test_eload_enable_without_an_answer_needs_yes(self):
        result, calls = _invoke_eload(
            ["NET1", "enable", "--json", "--box", "b"], value=None, input="",
            exit_code=8)
        assert calls == []
        assert result.stdout == ""

    def test_eload_enable_on_a_missing_net_sends_nothing(self):
        _, calls = _invoke_eload(
            ["NET1", "enable", "--yes", "--box", "b"], value=None, net=None)
        assert calls == []

    def test_eload_range_set_shows_the_cc_setting_it_brings_back(self):
        result, calls = _invoke_eload(
            ["NET1", "range", "low", "--box", "b"],
            value={"current_range": "Low", "current_setting": 0.1})
        assert calls[0]["action"] == "range"
        assert calls[0]["params"] == {"value": "LOW"}
        assert "Current range: Low" in result.output
        assert "CC setting in this range: 0.1 A" in result.output

    def test_eload_range_read_json(self):
        result, calls = _invoke_eload(
            ["NET1", "range", "--json", "--box", "b"],
            value={"current_range": "High", "current_setting": 1.2})
        assert calls[0]["params"] == {}
        assert json.loads(result.stdout) == {
            "netname": "NET1", "current_range": "High",
            "current_setting": 1.2, "action": "read"}

    def test_eload_von_set_with_no_latch(self):
        result, calls = _invoke_eload(
            ["NET1", "von", "2.5", "--no-latch", "--box", "b"],
            value={"von": 2.5, "von_latch": False})
        assert calls[0]["action"] == "von"
        assert calls[0]["params"] == {"value": 2.5, "latch": False}
        assert "Von: 2.5 V, latch off" in result.output

    def test_eload_von_read_json(self):
        result, calls = _invoke_eload(
            ["NET1", "von", "--json", "--box", "b"],
            value={"von": 0.0, "von_latch": True})
        assert calls[0]["params"] == {}
        assert json.loads(result.stdout) == {
            "netname": "NET1", "von": 0.0, "von_latch": True, "action": "read"}

    def test_eload_von_out_of_range_sends_nothing(self):
        _, calls = _invoke_eload(
            ["NET1", "von", "200", "--box", "b"], value=None, exit_code=1)
        assert calls == []

    def test_eload_range_rejects_an_unknown_name(self):
        _, calls = _invoke_eload(
            ["NET1", "range", "auto", "--box", "b"], value=None, exit_code=2)
        assert calls == []


# --------------------------------------------------------------------------- #
# Solar command: action dispatch, budget, message passthrough                 #
# --------------------------------------------------------------------------- #

def _invoke_solar(argv, *, message="ok", value=None):
    mod = importlib.import_module("cli.commands.power.solar")
    calls: list[dict] = []

    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout="default", **params):
        calls.append({"netname": netname, "action": action, "role": role,
                      "quiet": quiet, "http_timeout": http_timeout,
                      "params": params})
        return {"success": True, "message": message, "value": value}

    with ExitStack() as stack:
        for _p in _resolver_patchers(mod):
            stack.enter_context(_p)
        stack.enter_context(patch.object(mod, "post_net_command", fake_post))
        stack.enter_context(patch.object(mod, "display_nets", lambda *a, **k: None))
        stack.enter_context(patch.object(mod, "get_default_net", lambda ctx, t: None))
        result = CliRunner().invoke(mod.solar, argv, obj=_Obj(),
                                    catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result, calls


class TestSolarCommand:

    def test_set_dispatches_and_widens_budget(self):
        result, calls = _invoke_solar(
            ["solar1", "set", "--box", "b"],
            message="Solar simulator 'solar1' initialized and started in "
                    "PV simulation mode")
        assert calls[0] == {
            "netname": "solar1", "action": "set", "role": "solar",
            "quiet": True, "http_timeout": 120, "params": {}}
        assert "initialized and started in PV simulation mode" in result.output

    def test_stop_dispatches(self):
        _, calls = _invoke_solar(["solar1", "stop", "--box", "b"],
                                 message="Solar simulator 'solar1' stopped")
        assert calls[0]["action"] == "stop"
        assert calls[0]["http_timeout"] == 120

    def test_irradiance_read(self):
        result, calls = _invoke_solar(["solar1", "irradiance", "--box", "b"],
                                      message="1000.0", value=1000.0)
        assert calls[0]["action"] == "irradiance"
        assert calls[0]["params"] == {}
        assert calls[0]["http_timeout"] == 90
        assert "1000.0" in result.output

    def test_irradiance_set(self):
        _, calls = _invoke_solar(
            ["solar1", "irradiance", "800", "--box", "b"],
            message="800.0", value=800.0)
        assert calls[0]["params"] == {"value": 800.0}

    def test_irradiance_out_of_range_rejected_client_side(self):
        mod = importlib.import_module("cli.commands.power.solar")
        result = CliRunner().invoke(
            mod.solar, ["solar1", "irradiance", "2000", "--box", "b"],
            obj=_Obj())
        assert result.exit_code != 0
        assert "Irradiance must be between" in result.output

    def test_reads_print_message(self):
        for cmd, msg in (("mpp-current", "1.234 A"), ("mpp-voltage", "12.345 V"),
                         ("temperature", "25.0°C"), ("voc", "21.980 V")):
            result, calls = _invoke_solar(["solar1", cmd, "--box", "b"],
                                          message=msg)
            assert calls[0]["action"] == cmd.replace("-", "_")
            assert msg in result.output

    def test_resistance_set(self):
        _, calls = _invoke_solar(
            ["solar1", "resistance", "2.5", "--box", "b"],
            message="2.50", value=2.5)
        assert calls[0]["action"] == "resistance"
        assert calls[0]["params"] == {"value": 2.5}


# --------------------------------------------------------------------------- #
# Energy command: budget, output detail, --json                               #
# --------------------------------------------------------------------------- #

_ENERGY_VALUE = {
    "duration_s": 10.0, "energy_j": 1.234, "energy_wh": 0.000342778,
    "charge_c": 0.5678, "charge_ah": 0.000157722,
}
_STATS_VALUE = {
    "duration_s": 1.0,
    "current": {"mean": 0.001234, "min": 0.001, "max": 0.0015, "std": 0.0001},
    "voltage": {"mean": 3.3, "min": 3.29, "max": 3.31, "std": 0.005},
    "power": {"mean": 0.004072, "min": 0.0033, "max": 0.005, "std": 0.0003},
}


def _invoke_energy(argv):
    mod = importlib.import_module("cli.commands.measurement.energy")
    calls: list[dict] = []

    def fake_post(ctx, box_ip, netname, action, role=None, quiet=False,
                  http_timeout="default", **params):
        calls.append({"netname": netname, "action": action, "role": role,
                      "http_timeout": http_timeout, "params": params})
        value = _ENERGY_VALUE if action == "read_energy" else _STATS_VALUE
        return {"success": True, "value": value, "message": "ok"}

    with ExitStack() as stack:
        for _p in _resolver_patchers(mod):
            stack.enter_context(_p)
        stack.enter_context(patch.object(mod, "post_net_command", fake_post))
        stack.enter_context(patch.object(
            mod, "validate_net_exists", lambda ctx, ip, name, role: {"name": name}))
        stack.enter_context(patch.object(mod, "display_nets", lambda *a, **k: None))
        stack.enter_context(patch.object(mod, "get_default_net", lambda ctx, t: None))
        result = CliRunner().invoke(mod.energy, argv, obj=_Obj(),
                                    catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result, calls


class TestEnergyCommand:

    def test_read_widens_client_budget_past_duration(self):
        # Regression: `lager energy read` defaults to a 10s integration; the
        # old fixed 10s client timeout aborted the healthy default request.
        _, calls = _invoke_energy(["NET1", "read", "--box", "b"])
        assert calls[0]["action"] == "read_energy"
        assert calls[0]["params"]["duration"] == 10.0
        assert calls[0]["http_timeout"] == 40.0

    def test_read_long_duration_budget(self):
        # The old :5000 path allowed up to 120s integrations; the client budget
        # must scale with the requested duration.
        _, calls = _invoke_energy(
            ["NET1", "read", "--duration", "100", "--box", "b"])
        assert calls[0]["http_timeout"] == 130.0

    def test_read_prints_full_energy_breakdown(self):
        # Regression: the box's structured value (J/Wh, C/Ah) must be shown,
        # not discarded in favor of the lossy one-line message.
        result, _ = _invoke_energy(["NET1", "read", "--box", "b"])
        assert "Energy 'NET1'" in result.output
        assert "J" in result.output and "Wh" in result.output
        assert "Charge" in result.output and "Ah" in result.output

    def test_stats_prints_mean_min_max_std(self):
        result, calls = _invoke_energy(["NET1", "stats", "--box", "b"])
        assert calls[0]["action"] == "read_stats"
        for token in ("Current", "Voltage", "Power",
                      "mean=", "min=", "max=", "std="):
            assert token in result.output

    def test_read_json_output(self):
        result, _ = _invoke_energy(["NET1", "read", "--json", "--box", "b"])
        data = json.loads(result.output)
        assert data["netname"] == "NET1"
        assert data["energy_j"] == 1.234
        assert data["charge_ah"] == 0.000157722


# --------------------------------------------------------------------------- #
# Regression guard: no Tier-1 command still imports the :5000 exec helpers     #
# --------------------------------------------------------------------------- #

class TestNo5000Fallback:

    TIER1_MODULES = [
        "cli.commands.measurement.adc",
        "cli.commands.measurement.dac",
        "cli.commands.measurement.gpi",
        "cli.commands.measurement.gpo",
        "cli.commands.measurement.thermocouple",
        "cli.commands.measurement.watt",
        "cli.commands.measurement.energy",
        "cli.commands.power.eload",
        "cli.commands.power.supply",
        "cli.commands.power.battery",
        "cli.commands.power.solar",
        "cli.commands.communication.spi",
        "cli.commands.communication.i2c",
        "cli.commands.communication.usb",
        "cli.commands.communication.uart",
        "cli.commands.communication.ble",
        "cli.commands.communication.wifi",
        "cli.commands.communication.router",
        "cli.commands.communication.blufi",
        "cli.commands.development.arm",
        "cli.commands.utility.webcam",
    ]

    @pytest.mark.parametrize("module_name", TIER1_MODULES)
    def test_no_python_exec_helpers_imported(self, module_name):
        mod = importlib.import_module(module_name)
        for banned in ("run_python_internal", "run_impl_script", "run_backend"):
            assert not hasattr(mod, banned), (
                f"{module_name} still references {banned}; Tier-1 commands must "
                f"use post_net_command / the :9000 endpoints only.")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


class TestAMissingInstrumentIsNotFound:
    """The box reports an unplugged or silent instrument as a generic hardware
    error (HTTP 502). The CLI exits NOT_FOUND (3) for it, with the commands
    that show what is on the box, so an agent can tell it from other failures."""

    @pytest.fixture(autouse=True)
    def json_mode(self):
        from cli import output
        output.set_mode("json")
        yield
        output.reset_mode()

    @pytest.mark.parametrize("error", [
        "Hardware error: LJME_DEVICE_NOT_FOUND (1227)",
        "Hardware error: LabJack T7 not found on USB",
        "device-not-found: No Acroname hub detected on USB",
        "Hardware error: [Errno 19] No such device",
    ])
    def test_a_missing_device_exits_3_with_fixes(self, error, capsys):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(502, {"success": False, "error": error})
        got, _, err = TestPostNetCommandFailures._fail(fake_post, capsys)
        assert got == 3
        env = TestPostNetCommandFailures._envelope(err)
        assert env["code"] == "not_found"
        assert env["fixes"] == ["lager instruments --box 1.2.3.4", "lager nets --box 1.2.3.4"]

    def test_a_status_the_box_set_on_purpose_still_wins(self, capsys):
        def fake_post(url, json=None, timeout=None, headers=None):
            return _Resp(504, {"success": False, "error": "device not found before the timeout"})
        got, _, _ = TestPostNetCommandFailures._fail(fake_post, capsys)
        assert got == 5
