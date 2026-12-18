#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""What `lager debug NET flash` reports and records, and `--wait-boot`.

* `--json` adds `verified` (the programmer's read-back compare), `recorded`
  and `image` (the box's record of what is now on the target).
* `--verify` fails unless that compare passed, and exits 9, before flashing,
  against a box that cannot say.
* The client's description of the image -- its file name, `--fw-version`,
  and the repository state of the folder it lives in -- goes to the box as
  `image_meta`.
* `--wait-boot REGEX` pins the console cursor BEFORE flashing or resetting,
  then waits for REGEX on `--console` or the debug net's saved `console_net`;
  no match in `--timeout` is exit 5 with the lines it saw.
* `lager dut show --json` gives `{dut, firmware}`; without --json stdout is
  unchanged.
* `lager nets set-console` saves the console net.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
sys.path.insert(0, ROOT)

debug_mod = importlib.import_module("cli.commands.development.debug.commands")
console_mod = importlib.import_module("cli.commands.communication.console")
dut_mod = importlib.import_module("cli.commands.box.dut")
nets_mod = importlib.import_module("cli.commands.box.nets")
from cli.output import note_json_flag  # noqa: E402

NET = {"name": "debug1", "role": "debug", "channel": "NRF5340_XXAA_APP"}
IMAGE = {"net": "debug1", "state": "flashed", "sha256": "a" * 64, "fileName": "fw.hex",
         "format": "hex", "bytes": 12, "address": None, "flashedAt": "2026-12-17T00:00:00.000000Z",
         "version": None, "git": None, "verified": True, "source": "cli", "runId": None,
         "updatedAt": "2026-12-17T00:00:00.000000Z", "note": "last written by lager"}


class _Obj:
    pass


class FakeClient:
    def __init__(self, *, flash_result=None, features=("flash_verified",), events=None):
        self.calls = events if events is not None else []
        self.flash_result = flash_result if flash_result is not None else {
            "status": "flash_complete", "output": "O.K.", "programmed": True, "error": None,
            "verified": True, "image": IMAGE}
        self.features = list(features)
        self.flash_kwargs = None

    def get_debug_status(self, net=None, probe=False):
        return {"connected": True, "target_attached": True}

    def get_service_health(self, detailed=False):
        return {"status": "healthy", "features": self.features}

    def connect(self, net, **kwargs):
        return {}

    def disconnect(self, net, **kwargs):
        return {}

    def erase(self, net, speed='4000', transport='SWD', *, erase_start=None, erase_size=None):
        self.calls.append("erase")
        return {"status": "erase_complete", "output": "Erasing done.", "backend": "jlink"}

    def flash(self, firmware_file, **kwargs):
        self.calls.append("flash")
        self.flash_kwargs = kwargs
        return dict(self.flash_result)

    def reset(self, net, halt=False):
        self.calls.append("reset")
        return {}

    def close(self):
        pass


class FakeConsole:
    """Stands in for `lager console`'s box client (`_Box`)."""

    def __init__(self, ip, *, script=None, events=None):
        self.ip = ip
        self.reads = []
        self.script = list(script or [])
        self.events = events if events is not None else []

    def read(self, net, *, since=None, until=None, wait=0.0, max_lines=None, follow=False):
        self.reads.append({"net": net, "since": since, "until": until})
        if since == "now":
            self.events.append("pin")
            return {"lines": [], "next_cursor": 100, "truncated": False, "reason": "end"}
        if self.script:
            return self.script.pop(0)
        return {"lines": [], "next_cursor": 100, "truncated": False, "reason": "timeout"}


def run(command, client, args, net=None, console=None):
    obj = _Obj()
    obj.net_name = NET["name"]
    consoles = []

    def make_console(ip):
        c = console(ip) if console else FakeConsole(ip)
        consoles.append(c)
        return c

    with patch.object(debug_mod, "_resolve_box_with_username",
                      lambda ctx, box: ("1.2.3.4", "lagerdata")), \
         patch.object(debug_mod, "_get_debug_net", lambda ctx, box, net_name=None: net or NET), \
         patch.object(debug_mod, "_resolve_debug_scripts", lambda ctx, name, n: (None, None)), \
         patch.object(debug_mod, "_get_service_client", lambda box: client), \
         patch.object(debug_mod, "_target_attached", lambda c, n=None: True), \
         patch.object(console_mod, "_Box", make_console), \
         patch("time.sleep", lambda s: None), \
         note_json_flag():
        result = CliRunner().invoke(command, args + ["--box", "mybox"], obj=obj,
                                    catch_exceptions=False)
    result.consoles = consoles
    return result


def stdout_object(result):
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, result.stdout
    return json.loads(lines[0])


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
# verified / image / --verify
# ---------------------------------------------------------------------------

def test_json_reports_verified_and_the_record(hexfile):
    result = run(debug_mod.flash, FakeClient(), ["--hex", hexfile, "--json"])
    assert result.exit_code == 0, result.output
    out = stdout_object(result)
    assert out["verified"] is True
    assert out["recorded"] is True
    assert out["image"]["sha256"] == "a" * 64


def test_an_older_box_reports_nothing_recorded(hexfile):
    client = FakeClient(flash_result={"status": "flash_complete", "output": "O.K.",
                                      "programmed": True, "error": None})
    out = stdout_object(run(debug_mod.flash, client, ["--hex", hexfile, "--json"]))
    assert out["verified"] is None
    assert (out["recorded"], out["image"]) == (False, None)


def test_an_inconclusive_compare_warns_but_succeeds(hexfile):
    note = "WARNING: uncached verify skipped - could not read x"
    client = FakeClient(flash_result={"programmed": True, "output": "O.K.", "verified": None,
                                      "verify_note": note, "image": IMAGE})
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--json"])
    assert result.exit_code == 0, result.output
    assert stdout_object(result)["verify_note"] == note
    assert any('"warning"' in line for line in result.stderr.splitlines())


def test_verify_makes_an_inconclusive_compare_fail(hexfile):
    client = FakeClient(flash_result={"programmed": True, "output": "O.K.", "verified": None,
                                      "verify_note": "WARNING: uncached verify skipped",
                                      "image": IMAGE})
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--verify", "--json"])
    assert result.exit_code == 1, result.output
    assert envelope(result)["details"]["reason"] == "verify_inconclusive"


def test_verify_passes_a_confirmed_compare(hexfile):
    result = run(debug_mod.flash, FakeClient(), ["--hex", hexfile, "--verify", "--json"])
    assert result.exit_code == 0, result.output


def test_verify_on_an_old_box_is_9_before_anything_is_flashed(hexfile):
    client = FakeClient(features=())
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--verify", "--json"])
    assert result.exit_code == 9, result.output
    assert client.calls == []


# ---------------------------------------------------------------------------
# image_meta
# ---------------------------------------------------------------------------

def test_the_file_name_and_version_go_to_the_box(hexfile):
    client = FakeClient()
    run(debug_mod.flash, client, ["--hex", hexfile, "--fw-version", "1.4.2", "--no-git"])
    assert client.flash_kwargs["image_meta"] == {"fileName": "fw.hex", "version": "1.4.2"}


def test_outside_a_repository_there_is_no_vcs_entry(hexfile):
    client = FakeClient()
    with patch("cli.run_record.git_context", lambda path: (None, None)):
        run(debug_mod.flash, client, ["--hex", hexfile])
    assert "git" not in client.flash_kwargs["image_meta"]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs the git executable")
def test_inside_a_repository_the_commit_is_recorded(tmp_path):
    repo = tmp_path / "fw"
    repo.mkdir()
    image = repo / "app.hex"
    image.write_bytes(b":00000001FF\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    for args in (["init", "-q"], ["add", "app.hex"], ["commit", "-q", "-m", "x"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    client = FakeClient()
    run(debug_mod.flash, client, ["--hex", str(image)])
    vcs = client.flash_kwargs["image_meta"]["git"]
    assert len(vcs["commit"]) == 40
    assert vcs["dirty"] is False
    assert vcs["describe"]


# ---------------------------------------------------------------------------
# --wait-boot
# ---------------------------------------------------------------------------

MATCH = {"lines": [{"seq": 101, "t": 1.0, "text": "booting"},
                   {"seq": 102, "t": 1.1, "text": "app ready v1.4"}],
         "next_cursor": 103, "truncated": False, "reason": "matched",
         "match": {"seq": 102, "t": 1.1, "text": "app ready v1.4"}}


def test_wait_boot_pins_the_cursor_before_flashing_then_matches(hexfile):
    events = []
    client = FakeClient(events=events)
    result = run(debug_mod.flash, client,
                 ["--hex", hexfile, "--wait-boot", "app ready", "--console", "uart1", "--json"],
                 console=lambda ip: FakeConsole(ip, script=[MATCH], events=events))
    assert result.exit_code == 0, result.output
    assert events.index("pin") < events.index("flash")
    boot = stdout_object(result)["boot"]
    assert boot == {"console": "uart1", "pattern": "app ready", "matched": True,
                    "line": "app ready v1.4", "cursor": 102, "next_cursor": 103,
                    "after_s": boot["after_s"]}
    reads = result.consoles[0].reads
    assert reads[1] == {"net": "uart1", "since": "100", "until": "app ready"}


def test_no_match_is_exit_5_with_the_lines_seen(hexfile):
    lines = {"lines": [{"seq": 101, "t": 1.0, "text": "HardFault"}], "next_cursor": 102,
             "truncated": False, "reason": "timeout"}
    result = run(debug_mod.flash, FakeClient(),
                 ["--hex", hexfile, "--wait-boot", "app ready", "--console", "uart1",
                  "--timeout", "0.2", "--json"],
                 console=lambda ip: FakeConsole(ip, script=[lines]))
    assert result.exit_code == 5, result.output
    err = envelope(result)
    assert err["details"]["reason"] == "boot_banner_not_seen"
    assert err["details"]["lines_seen"] == ["HardFault"]
    assert err["details"]["console"] == "uart1"


def test_the_saved_console_net_is_the_default(hexfile):
    net = dict(NET, console_net="uart7")
    result = run(debug_mod.reset, FakeClient(), ["--wait-boot", "ready", "--json"], net=net,
                 console=lambda ip: FakeConsole(ip, script=[MATCH]))
    assert result.exit_code == 0, result.output
    assert stdout_object(result)["boot"]["console"] == "uart7"


def test_no_console_is_a_usage_error_before_anything_changes(hexfile):
    client = FakeClient()
    result = run(debug_mod.flash, client, ["--hex", hexfile, "--wait-boot", "ready"])
    assert result.exit_code == 2, result.output
    assert "set-console" in result.output
    assert client.calls == []


def test_wait_boot_with_halt_is_a_usage_error(hexfile):
    client = FakeClient()
    result = run(debug_mod.flash, client,
                 ["--hex", hexfile, "--wait-boot", "ready", "--console", "uart1", "--halt"])
    assert result.exit_code == 2, result.output
    assert client.calls == []


def test_console_without_wait_boot_is_a_usage_error(hexfile):
    result = run(debug_mod.flash, FakeClient(), ["--hex", hexfile, "--console", "uart1"])
    assert result.exit_code == 2, result.output


def test_a_box_without_the_console_service_stops_before_flashing(hexfile):
    from cli import exit_codes
    from cli.errors import die

    class OldBox(FakeConsole):
        def read(self, net, **kwargs):
            die("no console service", exit_code=exit_codes.NOT_SUPPORTED)

    client = FakeClient()
    result = run(debug_mod.flash, client,
                 ["--hex", hexfile, "--wait-boot", "ready", "--console", "uart1"],
                 console=OldBox)
    assert result.exit_code == 9, result.output
    assert client.calls == []


def test_reset_wait_boot_text_mode(hexfile):
    events = []
    result = run(debug_mod.reset, FakeClient(events=events),
                 ["--wait-boot", "ready", "--console", "uart1"],
                 console=lambda ip: FakeConsole(ip, script=[MATCH], events=events))
    assert result.exit_code == 0, result.output
    assert events.index("pin") < events.index("reset")
    assert "Boot pattern seen on uart1" in result.output


# ---------------------------------------------------------------------------
# lager dut show
# ---------------------------------------------------------------------------

CONTEXT = {"name": "widget", "mcu": "nrf5340"}


def _show(args, firmware):
    from cli.commands.box.dut import box_dut
    with patch.object(dut_mod, "_resolve_box", lambda ctx, box: "1.2.3.4"), \
         patch.object(dut_mod, "_read_bench_json", lambda ip: {"dut_context": CONTEXT}), \
         patch.object(dut_mod, "_extract_dut_block", lambda payload: ("dut_context", CONTEXT)), \
         patch.object(dut_mod, "_read_firmware", lambda ip: firmware):
        return CliRunner().invoke(box_dut, ["show", *args], catch_exceptions=False)


def test_dut_show_json_has_the_context_and_the_firmware():
    result = _show(["--json"], {"debug1": IMAGE})
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"dut": CONTEXT, "firmware": {"debug1": IMAGE}}


def test_dut_show_json_on_an_old_box_has_null_firmware():
    result = _show(["--json"], None)
    assert json.loads(result.stdout)["firmware"] is None


def test_dut_show_plain_stdout_is_unchanged():
    result = _show([], {"debug1": IMAGE})
    assert result.stdout == json.dumps(CONTEXT, indent=2) + "\n"
    assert "debug1: fw.hex" in result.stderr


def test_read_firmware_never_fails_the_command():
    class Broken:
        def __init__(self, *a, **kw):
            pass

        def get_images(self):
            raise OSError("no route")

        def close(self):
            pass

    with patch("cli.commands.development.debug.service_client.DebugServiceClient", Broken):
        assert dut_mod._read_firmware("1.2.3.4") is None


# ---------------------------------------------------------------------------
# lager nets set-console
# ---------------------------------------------------------------------------

SAVED = [{"name": "debug1", "role": "debug"}, {"name": "uart1", "role": "uart"},
         {"name": "vbat", "role": "power-supply"}]


def _set_console(*args):
    calls = []
    with patch.object(nets_mod, "_resolve_box", lambda ctx, box: "1.2.3.4"), \
         patch.object(nets_mod, "_fetch_saved_nets", lambda ctx, box: SAVED), \
         patch.object(nets_mod, "_box_request",
                      lambda ctx, box, method, path, json_body=None: calls.append(
                          (method, path, json_body))):
        result = CliRunner().invoke(nets_mod.nets, ["set-console", *args],
                                    catch_exceptions=False)
    return result, calls


def test_set_console_saves_it():
    result, calls = _set_console("debug1", "uart1")
    assert result.exit_code == 0, result.output
    assert calls == [("PUT", "/nets/debug1/console", {"console_net": "uart1"})]


def test_set_console_none_clears_it():
    _result, calls = _set_console("debug1", "none")
    assert calls == [("PUT", "/nets/debug1/console", {"console_net": None})]


def test_set_console_refuses_a_non_uart_net():
    result, calls = _set_console("debug1", "vbat")
    assert result.exit_code == 1
    assert calls == []
