# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager scope NET stream ...` in JSON output mode (#931).

The stream subcommands run cli/impl/measurement/scope_stream.py on the box.
In JSON mode the script prints one JSON line on stdout, the result or an
error, and the CLI turns that line into its own output: one object on stdout
on success, the error envelope on stderr (with the script's hint in `fixes`)
on failure. These tests run the real script in-process as the box, against a
scripted oscilloscope daemon, so both halves of that protocol are pinned
together.
"""

from __future__ import annotations

import importlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from cli import exit_codes, output

scope_mod = importlib.import_module("cli.commands.measurement.scope")
impl = importlib.import_module("cli.impl.measurement.scope_stream")
StreamDatatypes = importlib.import_module("cli.core.utils").StreamDatatypes


class _Obj:
    pass


RUNNING = {
    "GetChannelCount": {"channel_count": 4},
    "IsReady": {"is_ready": True},
    "GetState": {"state": {}},
    "StopAcquisition": {},
    "SetVoltsPerDiv": {},
    "SetTimePerDiv": {},
}


def _run(args, replies=RUNNING, record=None, json_mode=True):
    """Run `lager scope ...` with the real box script answering.

    ``replies`` maps a daemon command to its reply; ``record`` stands in for
    the capture subscription. Returns the CliRunner result.
    """
    def send_command(command):
        return dict(replies.get(command["command"], {"error": "no reply"}))

    def fake_exec(ctx, path, box_ip, env=(), callback=None, **kwargs):
        data = next(item.split("=", 1)[1] for item in env
                    if item.startswith("LAGER_COMMAND_DATA="))
        out, err, code = io.StringIO(), io.StringIO(), 0
        with patch.dict(os.environ, {"LAGER_COMMAND_DATA": data}), \
                patch.object(impl, "send_command", send_command), \
                patch.object(impl, "_daemon_uri_for", lambda net: "ws://box:8085"), \
                patch.object(impl, "_cannot_stream", lambda net: None), \
                patch.object(impl, "_record", record or _no_record), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                impl.main()
            except SystemExit as exc:
                code = exc.code or 0
        if callback is None:
            # Text mode: the real exec streams the script's output straight out.
            import click
            click.echo(out.getvalue(), nl=False)
            click.echo(err.getvalue(), nl=False, err=True)
            return None
        context = None
        for datatype, content in ((StreamDatatypes.STDOUT, out.getvalue().encode()),
                                  (StreamDatatypes.STDERR, err.getvalue().encode()),
                                  (StreamDatatypes.EXIT, code)):
            done, context = callback(datatype, content, context)
            if done:
                return context
        return None

    if json_mode:
        output.set_mode("json")
    with patch.object(scope_mod, "run_python_internal", fake_exec), \
            patch.object(scope_mod, "resolve_box_locked", lambda *a, **k: "192.0.2.10"), \
            patch.object(scope_mod, "validate_net_exists",
                         lambda ctx, ip, name, role: {"name": name,
                                                      "instrument": "Picoscope_2000"}), \
            patch.object(scope_mod, "get_default_net", lambda ctx, t: None), \
            patch("cli.commands.box._ssh.resolve_box_user", lambda ip: "lagerdata"), \
            patch("cli.gateway_auth.auth_server_for_box", lambda ip: None):
        return CliRunner().invoke(scope_mod.scope, args, obj=_Obj())


async def _no_record(duration, max_samples, netname):
    raise impl.CaptureError(
        "the scope is not acquiring",
        hint=f"Start it first: lager scope {netname} stream start")


def _one_object(result):
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1, result.stdout
    return json.loads(lines[0])


def _envelope(result):
    assert result.stdout == "", result.stdout
    lines = [json.loads(line) for line in result.stderr.strip().splitlines()]
    assert all(set(line) <= {"error", "warning"} for line in lines), lines
    errors = [line["error"] for line in lines if "error" in line]
    assert len(errors) == 1, lines
    return errors[0]


class TestStatus:
    def test_a_ready_scope_is_one_object(self):
        result = _run(["pico1", "stream", "status"])
        assert result.exit_code == 0, result.output
        assert _one_object(result) == {
            "netname": "pico1", "status": "success", "daemon": "running",
            "command_port": 8085, "channels": 4, "ready": True}
        assert result.stderr == ""

    def test_a_daemon_that_does_not_answer_is_an_envelope(self):
        replies = {"GetChannelCount": {"unreachable": True, "error": "refused"}}
        result = _run(["pico1", "stream", "status"], replies)
        assert result.exit_code == exit_codes.FAILURE
        env = _envelope(result)
        assert env["problem"] == "the oscilloscope daemon is not running: refused"
        assert env["fixes"] == ["Restart the box container to start the daemon."]

    def test_text_mode_is_unchanged(self):
        result = _run(["pico1", "stream", "status"], json_mode=False)
        assert result.exit_code == 0
        assert result.stdout.splitlines()[0] == "Oscilloscope daemon: RUNNING"


class TestStop:
    def test_stop_is_one_object(self):
        result = _run(["pico1", "stream", "stop"])
        assert result.exit_code == 0, result.output
        assert _one_object(result) == {"netname": "pico1", "status": "success",
                                       "message": "Streaming stopped"}

    def test_a_refused_stop_is_an_envelope(self):
        result = _run(["pico1", "stream", "stop"],
                      {"StopAcquisition": {"error": "scope busy"}})
        assert result.exit_code == exit_codes.FAILURE
        assert _envelope(result)["problem"] == "cannot stop acquisition: scope busy"


class TestCapture:
    def test_a_stopped_scope_is_an_envelope_with_the_hint_as_a_fix(self):
        result = _run(["pico1", "stream", "capture", "-d", "1"])
        assert result.exit_code == exit_codes.FAILURE
        env = _envelope(result)
        assert env["problem"] == "the scope is not acquiring"
        assert env["fixes"] == ["Start it first: lager scope pico1 stream start"]

    def test_a_capture_is_one_object(self, tmp_path):
        async def record(duration, max_samples, netname):
            return []
        with patch.object(impl, "write_csv", lambda path, frames, n: (2, 10)):
            result = _run(["pico1", "stream", "capture", "-d", "1",
                           "-o", str(tmp_path / "out.csv")], record=record)
        assert result.exit_code == 0, result.output
        obj = _one_object(result)
        assert obj["status"] == "success"
        assert (obj["captures"], obj["total_samples"]) == (2, 10)

    @pytest.mark.parametrize("duration", ["nan", "inf", "0"])
    def test_a_duration_out_of_range_is_refused_before_the_box(self, duration):
        # NaN compares false against both bounds, so it once passed the range
        # check and then crashed on int(nan) when the timeout was computed.
        result = _run(["pico1", "stream", "capture", "-d", duration],
                      json_mode=False)
        assert result.exit_code == 1, result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Duration must be between" in result.stderr

    def test_a_bad_option_on_the_box_is_a_usage_envelope(self, tmp_path):
        result = _run(["pico1", "stream", "capture", "-d", "1",
                       "-o", str(tmp_path / "missing" / "out.csv")])
        assert result.exit_code == exit_codes.USAGE
        assert _envelope(result)["problem"].startswith("Output directory does not exist")


class TestConfig:
    def test_config_lists_what_it_applied(self):
        result = _run(["pico1", "stream", "config", "-v", "0.5", "-t", "0.01"])
        assert result.exit_code == 0, result.output
        obj = _one_object(result)
        assert obj["applied"] == ["set channel A to 0.5 V/div",
                                  "set the timebase to 0.01 s/div"]

    def test_nothing_to_change_is_a_usage_envelope(self):
        result = _run(["pico1", "stream", "config"])
        assert result.exit_code == exit_codes.USAGE
        assert "at least one setting" in _envelope(result)["problem"]


class TestStart:
    def test_a_refused_setting_is_an_envelope_and_nothing_on_stdout(self):
        replies = dict(RUNNING, EnableChannel={"error": "channel C absent"})
        result = _run(["pico1", "stream", "start", "-c", "C"], replies)
        assert result.exit_code == exit_codes.FAILURE
        assert _envelope(result)["problem"] == "cannot enable channel C: channel C absent"


@pytest.mark.parametrize("stderr, problem", [
    (b"Traceback (most recent call last):\nKeyError: 'x'\n", "KeyError: 'x'"),
    (b"Error: something broke\n", "something broke"),
    (b"", "the scope stream command printed no result"),
])
def test_a_script_that_crashes_is_still_an_envelope(stderr, problem):
    def fake_exec(ctx, path, box_ip, env=(), callback=None, **kwargs):
        context = None
        for item in ((StreamDatatypes.STDOUT, b"half a line"),
                     (StreamDatatypes.STDERR, stderr),
                     (StreamDatatypes.EXIT, 255)):
            done, context = callback(*item, context)
            if done:
                return context
    output.set_mode("json")
    with patch.object(scope_mod, "run_python_internal", fake_exec):
        import click

        @click.command()
        @click.pass_context
        def cmd(ctx):
            scope_mod._run_stream_json(ctx, "192.0.2.10",
                                       {"action": "stream_status", "params": {}})
        result = CliRunner().invoke(cmd, [])
    assert result.exit_code == exit_codes.FAILURE
    assert _envelope(result)["problem"] == problem
