# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager debug NET gdbserver --rtt --until`, and the waits before the stream.

* ``--until REGEX`` ends the RTT stream on a match (exit 0). With
  ``--duration``, a pattern that never appears exits 5, as ``lager uart
  --until`` does.
* The fixed 3.0 s wait after starting the GDB server and the fixed 3.5 s wait
  after ``--rtt-reset`` are polls now: the box's ``/debug/status`` and
  ``/debug/rtt/probe``, bounded by ``--rtt-timeout``. A box without the probe
  endpoint (404) gets the old 3.5 s wait.

The box is mocked at the ``DebugServiceClient`` boundary, as in
test_gdbserver_interactive_rtt.py.
"""

from __future__ import annotations

import importlib
import inspect
import os
import sys
import types
from unittest.mock import MagicMock, patch

import requests
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

try:
    import socketio  # noqa: F401
except ImportError:
    _stub = types.ModuleType("socketio")
    _stub.__getattr__ = lambda attr: MagicMock()
    sys.modules["socketio"] = _stub

debug_mod = importlib.import_module("cli.commands.development.debug.commands")

BOX_IP = "1.2.3.4"
NET = {"name": "dbg1", "role": "debug", "channel": "NRF52840_XXAA",
       "address": "USB0::0x1366::0x0101::000051014439::INSTR"}


class _Obj:
    pass


def _http_error(status, text=''):
    resp = requests.Response()
    resp.status_code = status
    resp._content = text.encode()
    return requests.exceptions.HTTPError(f'{status}', response=resp)


class Client:
    """DebugServiceClient stand-in: a scripted box."""

    def __init__(self, chunks=(), status=(True,), reset_errors=(), probe=(True,)):
        self.chunks = list(chunks)
        self.status = list(status)
        self.reset_errors = list(reset_errors)
        self.probe = list(probe)
        self.calls = []
        self.stream_closed = False

    def get_info(self, net):
        return {"connected": False}

    def connect(self, net, **kw):
        self.calls.append("connect")
        return {"gdb_server": {"status": "started", "gdb_port": 2331}, "backend": "jlink"}

    def get_debug_status(self, net, probe=False):
        self.calls.append("status")
        running = self.status.pop(0) if len(self.status) > 1 else self.status[0]
        return {"gdbserver_running": running, "connected": running}

    def reset(self, net, halt=False):
        self.calls.append("reset")
        if self.reset_errors:
            raise self.reset_errors.pop(0)
        return {}

    def rtt_probe(self, net, channel=0, **kw):
        self.calls.append("probe")
        found = self.probe.pop(0) if len(self.probe) > 1 else self.probe[0]
        if isinstance(found, Exception):
            raise found
        return {"found": found}

    def rtt(self, net=None, channel=0, timeout=None, **kwargs):
        self.calls.append("rtt")
        self.rtt_timeout = timeout

        def gen():
            try:
                for c in self.chunks:
                    yield c
            finally:
                self.stream_closed = True
        return gen()

    def close(self):
        self.calls.append("close")


def run(client, args):
    obj = _Obj()
    obj.net_name = NET["name"]
    sleeps = []
    with patch.object(debug_mod, "_resolve_box_with_username",
                      lambda ctx, box: (BOX_IP, "lagerdata")), \
         patch.object(debug_mod, "_get_debug_net", lambda ctx, box, net_name=None: NET), \
         patch.object(debug_mod, "_resolve_debug_scripts", lambda ctx, n, d: (None, None)), \
         patch.object(debug_mod, "_get_service_client", lambda box: client), \
         patch.object(debug_mod, "choose_route", lambda box, port: debug_mod.ROUTE_DIRECT), \
         patch("time.sleep", lambda s: sleeps.append(s)):
        result = CliRunner().invoke(debug_mod.gdbserver, args, obj=obj,
                                    catch_exceptions=False)
    return result, sleeps


class TestUntilUsage:
    def test_needs_an_rtt_stream(self):
        client = Client()
        result, _ = run(client, ["--until", "ready"])
        assert result.exit_code == 2
        assert client.calls == [], "rejected before any box traffic"

    def test_not_with_interactive(self):
        result, _ = run(Client(), ["--rtt", "--interactive", "--until", "ready"])
        assert result.exit_code == 2

    def test_a_bad_regex(self):
        result, _ = run(Client(), ["--rtt", "--until", "("])
        assert result.exit_code == 2 and "--until" in result.output


class TestUntil:
    def test_a_match_ends_the_stream_and_exits_0(self):
        client = Client(chunks=[b"boo", b"ting\nrea", b"dy\n", b"after the match\n"])
        result, _ = run(client, ["--rtt", "--quiet", "--until", r"ready"])
        assert result.exit_code == 0, result.output
        assert "booting\nready\n" in result.output
        assert "after the match" not in result.output
        assert client.stream_closed, "the HTTP stream is closed on the match"

    def test_no_match_before_duration_exits_5(self):
        client = Client(chunks=[b"booting\n"])
        result, _ = run(client, ["--rtt", "--quiet", "--until", "ready", "--duration", "0.1"])
        assert result.exit_code == 5
        assert "did not appear before --duration ended" in result.output
        assert client.rtt_timeout == 0.1

    def test_a_stream_that_ends_early_without_a_match_exits_1(self):
        result, _ = run(Client(chunks=[b"booting\n"]), ["--rtt", "--quiet", "--until", "ready"])
        assert result.exit_code == 1
        assert "ended before the --until pattern appeared" in result.output

    def test_without_until_the_stream_is_unchanged(self):
        result, _ = run(Client(chunks=[b"a\n", b"b\n"]), ["--rtt", "--quiet"])
        assert result.exit_code == 0 and "a\nb\n" in result.output


class TestWaitsArePolls:
    def test_no_fixed_sleeps_remain(self):
        source = inspect.getsource(debug_mod._gdbserver_post_connect)
        assert "time.sleep(3.0)" not in source
        assert "time.sleep(3.5)" not in source

    def test_rtt_waits_for_the_server_then_streams(self):
        client = Client(chunks=[b"x\n"], status=(False, False, True))
        result, sleeps = run(client, ["--rtt", "--quiet"])
        assert result.exit_code == 0
        assert client.calls[:4] == ["connect", "status", "status", "status"]
        assert "probe" not in client.calls, "plain --rtt does not scan for the block"
        assert sleeps and max(sleeps) < 1.0

    def test_rtt_reset_retries_the_reset_then_polls_for_the_block(self):
        not_yet = _http_error(400, '{"error": "No debugger connection found"}')
        client = Client(chunks=[b"boot\n"], reset_errors=[not_yet],
                        probe=(False, False, True))
        result, sleeps = run(client, ["--rtt-reset", "--quiet"])
        assert result.exit_code == 0, result.output
        order = [c for c in client.calls if c in ("reset", "probe", "rtt")]
        assert order == ["reset", "reset", "probe", "probe", "probe", "rtt"]
        assert 3.5 not in sleeps and 3.0 not in sleeps

    def test_another_reset_error_is_not_retried(self):
        client = Client(reset_errors=[_http_error(500, '{"error": "probe gone"}')])
        result, _ = run(client, ["--rtt-reset", "--quiet"])
        assert result.exit_code == 1
        assert client.calls.count("reset") == 1

    def test_an_old_box_without_the_probe_gets_the_old_wait(self):
        client = Client(chunks=[b"boot\n"], probe=(_http_error(404, 'Unknown endpoint'),))
        result, sleeps = run(client, ["--rtt-reset", "--quiet"])
        assert result.exit_code == 0
        assert sleeps.count(3.5) == 1
        assert client.calls.count("probe") == 1

    def test_a_block_never_found_warns_and_streams_anyway(self):
        client = Client(chunks=[b"boot\n"], probe=(False,))
        result, _ = run(client, ["--rtt-reset", "--rtt-timeout", "0.5"])
        assert result.exit_code == 0
        assert "no RTT control block found within 0.5 s" in result.output
        assert "rtt" in client.calls
