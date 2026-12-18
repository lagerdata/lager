#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager debug NET flash|erase|reset` exit with a specific code, not a blanket 1.

    3 not_found, 4 unreachable, 5 timeout, 6 locked (the probe is busy),
    9 not_supported, 12 bench_fault (the probe failed), else 1.

A target that does not answer the probe is 1 with
``details.reason: target_not_responding``, never 12: the firmware an agent
just flashed can lock out the debug pins, and the agent must not be told
the bench is broken.

The box's classifier (box/lager/debug/failure.py) and the CLI's
(failure_codes.py) read the same programmer text; this file pins their text
lists together, so an older box's output and a newer box's ``reason`` agree.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
from unittest.mock import patch

import pytest
import requests
from click.testing import CliRunner

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
sys.path.insert(0, ROOT)

debug_mod = importlib.import_module("cli.commands.development.debug.commands")
codes = importlib.import_module("cli.commands.development.debug.failure_codes")
from cli.output import note_json_flag  # noqa: E402

NET = {"name": "debug1", "role": "debug", "channel": "NRF5340_XXAA_APP"}


def _box_failure_module():
    path = os.path.join(ROOT, "box", "lager", "debug", "failure.py")
    spec = importlib.util.spec_from_file_location("_box_debug_failure_for_pin", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Obj:
    pass


def _http_error(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return requests.exceptions.HTTPError(f"{status} Error", response=response)


class FakeClient:
    def __init__(self, *, flash_result=None, flash_error=None, erase_result=None,
                 erase_error=None, reset_error=None, connect_error=None, features=()):
        self.calls = []
        self.flash_result = flash_result or {"status": "flash_complete", "output": "O.K.",
                                             "programmed": True, "error": None}
        self.flash_error = flash_error
        self.erase_result = erase_result or {"status": "erase_complete",
                                             "output": "Erasing done.", "backend": "jlink"}
        self.erase_error = erase_error
        self.reset_error = reset_error
        self.connect_error = connect_error
        self.features = list(features)

    def get_debug_status(self, net=None, probe=False):
        return {"connected": self.connect_error is None, "target_attached": None}

    def get_service_health(self, detailed=False):
        return {"status": "healthy", "features": self.features}

    def connect(self, net, **kwargs):
        self.calls.append("connect")
        if self.connect_error:
            raise self.connect_error
        return {"status": "connected"}

    def disconnect(self, net, **kwargs):
        self.calls.append("disconnect")
        return {}

    def erase(self, net, speed='4000', transport='SWD', *, erase_start=None, erase_size=None):
        self.calls.append("erase")
        if self.erase_error:
            raise self.erase_error
        return dict(self.erase_result)

    def flash(self, firmware_file, **kwargs):
        self.calls.append("flash")
        self.flash_kwargs = kwargs
        if self.flash_error:
            raise self.flash_error
        return dict(self.flash_result)

    def reset(self, net, halt=False):
        self.calls.append("reset")
        if self.reset_error:
            raise self.reset_error
        return {"status": "reset_complete"}

    def close(self):
        pass


def run(command, client, args, net=None):
    obj = _Obj()
    obj.net_name = NET["name"]
    with patch.object(debug_mod, "_resolve_box_with_username",
                      lambda ctx, box: ("1.2.3.4", "lagerdata")), \
         patch.object(debug_mod, "_get_debug_net", lambda ctx, box, net_name=None: net or NET), \
         patch.object(debug_mod, "_resolve_debug_scripts", lambda ctx, name, n: (None, None)), \
         patch.object(debug_mod, "_get_service_client", lambda box: client), \
         patch.object(debug_mod, "_target_attached", lambda c, n=None: True), \
         patch("time.sleep", lambda s: None), \
         note_json_flag():
        return CliRunner().invoke(command, args + ["--box", "mybox"], obj=obj,
                                  catch_exceptions=False)


def envelope(result):
    lines = [line for line in result.stderr.splitlines() if line.startswith('{"error"')]
    assert lines, result.stderr
    return json.loads(lines[-1])["error"]


@pytest.fixture
def hexfile(tmp_path):
    path = tmp_path / "fw.hex"
    path.write_bytes(b":00000001FF\n")
    return str(path)


# ---------------------------------------------------------------------------
# The two classifiers agree
# ---------------------------------------------------------------------------

def test_the_cli_and_box_text_lists_are_the_same():
    box = _box_failure_module()
    assert codes.PROBE_UNUSABLE_TEXT == box.PROBE_UNUSABLE_TEXT
    assert codes.TARGET_NOT_RESPONDING_TEXT == box.TARGET_NOT_RESPONDING_TEXT
    assert codes._VERIFY_FAILED_RE.pattern == box._VERIFY_FAILED_RE.pattern
    assert codes._PROGRAMMING_FAILED_RE.pattern == box._PROGRAMMING_FAILED_RE.pattern
    for name in ("TARGET_NOT_RESPONDING", "PROGRAMMING_FAILED", "VERIFY_FAILED",
                 "VERIFY_INCONCLUSIVE", "PROBE_UNUSABLE", "PROBE_ERROR", "PROBE_BUSY"):
        assert getattr(codes, name) == getattr(box, name), name
    assert codes.BENCH_REASONS == box.BENCH_REASONS


@pytest.mark.parametrize("text", [
    "Connecting to J-Link via USB...FAILED",
    "ERROR: Could not connect to target.",
    "ERROR: Verify failed.",
    "Failed to download RAMCode!",
    "something the programmer has never said",
])
def test_the_cli_reads_text_as_the_box_does(text):
    assert codes.reason_from_text(text) == _box_failure_module()._classify_text(text)


# ---------------------------------------------------------------------------
# flash
# ---------------------------------------------------------------------------

FAILURES = [
    # (description, client kwargs, exit code, reason)
    ("box says target not responding",
     {"flash_result": {"programmed": False, "error": "Could not connect to target.",
                       "reason": "target_not_responding", "output": ""}},
     1, "target_not_responding"),
    ("box says the probe failed",
     {"flash_result": {"programmed": False, "error": "JLinkExe exited",
                       "reason": "probe_unusable", "output": "",
                       "fault": {"bench_fault": True, "net": "debug1", "role": "debug"}}},
     12, "probe_unusable"),
    ("older box, probe text",
     {"flash_result": {"output": "Downloading file\nConnecting to J-Link via USB...FAILED"}},
     12, "probe_unusable"),
    ("older box, target text",
     {"flash_result": {"output": "ERROR: Could not connect to target."}},
     1, "target_not_responding"),
    ("verify mismatch",
     {"flash_result": {"programmed": False, "error": "ERROR: Verify failed.", "output": ""}},
     1, "verify_failed"),
    ("request timeout", {"flash_error": requests.exceptions.ReadTimeout("slow")},
     5, "request_timeout"),
    ("service down", {"flash_error": requests.exceptions.ConnectionError("refused")},
     4, "debug_service_unreachable"),
    ("probe busy",
     {"flash_error": _http_error(503, {"error": "probe busy", "reason": "probe_busy"})},
     6, "probe_busy"),
    ("500 with a fault",
     {"flash_error": _http_error(500, {"error": "J-Link went away", "reason": "probe_error",
                                       "fault": {"bench_fault": True, "net": "debug1"}})},
     12, "probe_error"),
]


@pytest.mark.parametrize("desc,kwargs,code,reason", FAILURES, ids=[f[0] for f in FAILURES])
def test_flash_json_exit_codes(hexfile, desc, kwargs, code, reason):
    client = FakeClient(**kwargs)
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--no-erase", "--json"])
    assert result.exit_code == code, result.output
    err = envelope(result)
    assert err["exit_code"] == code
    assert err["details"]["reason"] == reason
    assert result.stdout.strip() == ""


@pytest.mark.parametrize("desc,kwargs,code,reason", FAILURES, ids=[f[0] for f in FAILURES])
def test_flash_text_mode_gets_the_same_codes(hexfile, desc, kwargs, code, reason):
    client = FakeClient(**kwargs)
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--no-erase"])
    assert result.exit_code == code, result.output
    if code == 12:
        assert "bench fault" in result.output


def test_a_bench_fault_names_the_net(hexfile):
    client = FakeClient(flash_result={"output": "Connecting to J-Link via USB...FAILED"})
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--no-erase", "--json"])
    assert envelope(result)["details"]["net"] == "debug1"
    assert envelope(result)["code"] == "bench_fault"


def test_a_pre_erase_probe_failure_is_a_bench_fault(hexfile):
    client = FakeClient(erase_result={"output": "Connecting to J-Link via USB...FAILED"})
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--json"])
    assert result.exit_code == 12, result.output
    assert "flash" not in client.calls


def test_an_auto_connect_that_cannot_reach_the_service_is_4(hexfile):
    client = FakeClient(connect_error=requests.exceptions.ConnectionError("refused"))
    with patch.object(debug_mod, "_target_attached", lambda c, n=None: None), \
         patch.object(debug_mod, "_is_connected", lambda c, n=None: False):
        obj = _Obj()
        obj.net_name = NET["name"]
        with patch.object(debug_mod, "_resolve_box_with_username",
                          lambda ctx, box: ("1.2.3.4", "lagerdata")), \
             patch.object(debug_mod, "_get_debug_net", lambda ctx, box, net_name=None: NET), \
             patch.object(debug_mod, "_resolve_debug_scripts", lambda ctx, name, n: (None, None)), \
             patch.object(debug_mod, "_get_service_client", lambda box: client), \
             note_json_flag():
            result = CliRunner().invoke(debug_mod.flash, ["--hex", hexfile, "--json",
                                                          "--box", "mybox"],
                                        obj=obj, catch_exceptions=False)
    assert result.exit_code == 4, result.output
    assert "flash" not in client.calls


def test_an_auto_connect_the_probe_refuses_is_12(hexfile):
    client = FakeClient(connect_error=_http_error(
        500, {"error": "JLinkGDBServer not found", "reason": "probe_unusable",
              "fault": {"bench_fault": True, "net": "debug1", "role": "debug"}}))
    with patch.object(debug_mod, "_target_attached", lambda c, n=None: None), \
         patch.object(debug_mod, "_is_connected", lambda c, n=None: False):
        obj = _Obj()
        obj.net_name = NET["name"]
        with patch.object(debug_mod, "_resolve_box_with_username",
                          lambda ctx, box: ("1.2.3.4", "lagerdata")), \
             patch.object(debug_mod, "_get_debug_net", lambda ctx, box, net_name=None: NET), \
             patch.object(debug_mod, "_resolve_debug_scripts", lambda ctx, name, n: (None, None)), \
             patch.object(debug_mod, "_get_service_client", lambda box: client), \
             note_json_flag():
            result = CliRunner().invoke(debug_mod.flash, ["--hex", hexfile, "--json",
                                                          "--box", "mybox"],
                                        obj=obj, catch_exceptions=False)
    assert result.exit_code == 12, result.output


# ---------------------------------------------------------------------------
# erase / reset
# ---------------------------------------------------------------------------

def test_erase_probe_failure_is_12():
    client = FakeClient(erase_error=_http_error(
        500, {"error": "Erase failed: Connecting to J-Link via USB...FAILED",
              "reason": "probe_unusable", "fault": {"bench_fault": True, "net": "debug1"}}))
    result = run(debug_mod.erase, client, ["--yes", "--json"])
    assert result.exit_code == 12, result.output


def test_erase_target_failure_text_is_1():
    client = FakeClient(erase_result={"output": "Could not connect to target."})
    result = run(debug_mod.erase, client, ["--yes", "--json"])
    assert result.exit_code == 1, result.output
    assert envelope(result)["details"]["reason"] == "target_not_responding"


def test_erase_timeout_is_5():
    client = FakeClient(erase_error=requests.exceptions.ReadTimeout("slow"))
    result = run(debug_mod.erase, client, ["--yes"])
    assert result.exit_code == 5, result.output


def test_reset_unreachable_is_4():
    client = FakeClient(reset_error=requests.exceptions.ConnectionError("refused"))
    result = run(debug_mod.reset, client, ["--json"])
    assert result.exit_code == 4, result.output


def test_reset_probe_fault_is_12():
    client = FakeClient(reset_error=_http_error(
        500, {"error": "J-Link went away", "reason": "probe_error",
              "fault": {"bench_fault": True, "net": "debug1"}}))
    result = run(debug_mod.reset, client, ["--json"])
    assert result.exit_code == 12, result.output
    assert envelope(result)["details"]["net"] == "debug1"


def test_reset_with_no_session_stays_1():
    client = FakeClient(reset_error=_http_error(400, {"error": "No debugger connection found"}))
    result = run(debug_mod.reset, client, ["--json"])
    assert result.exit_code == 1, result.output
    assert envelope(result)["details"]["reason"] == "not_connected"
