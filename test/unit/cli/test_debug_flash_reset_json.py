#!/usr/bin/env python3

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager debug NET flash|erase|reset --json` print one result object.

An agent that flashes a target needs to know what it flashed, not just that
the command exited 0. Each command prints one JSON object on stdout with the
same core keys:

    net, image_sha256, format, bytes, erased, duration_s

`erase --json` already printed the box's own result. The core keys are added
to it; the keys it had stay.

A failure under --json is the error envelope on stderr, with nothing on
stdout. The exit code is the same as in text mode (1). The text mode output
is unchanged.

The box is mocked at the `DebugServiceClient` boundary, so no hardware or
network is touched. The commands run inside `note_json_flag()`, as
`cli.main` runs them, so a command's own `--json` selects the envelope.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

debug_mod = importlib.import_module("cli.commands.development.debug.commands")
from cli.output import note_json_flag  # noqa: E402

NET = {"name": "debug1", "role": "debug", "channel": "NRF5340_XXAA_APP"}
CORE_KEYS = {"net", "image_sha256", "format", "bytes", "erased", "duration_s"}


class _Obj:
    """Settable stand-in for the LagerContext (the group stashes `net_name`)."""


class FakeClient:
    """Records each box call. Signatures mirror `DebugServiceClient`."""

    def __init__(self, *, flash_verdict=None, erase_output="Erase completed",
                 reset_error=None, flash_output="Programming done"):
        self.calls: list[str] = []
        self.flash_verdict = {"programmed": True} if flash_verdict is None else flash_verdict
        self.erase_output = erase_output
        self.reset_error = reset_error
        self.flash_output = flash_output
        self.flash_kwargs = None

    def get_debug_status(self, net, probe=False):
        return {"connected": True, "target_attached": True}

    def connect(self, net, speed=None, force=False, halt=False, gdb=False,
                gdb_port=None, jlink_script=None, openocd_config=None):
        self.calls.append("connect")
        return {"status": "connected"}

    def disconnect(self, net, keep_jlink_running=False):
        self.calls.append("disconnect")
        return {"status": "disconnected"}

    def erase(self, net, speed='4000', transport='SWD', *, erase_start=None,
              erase_size=None):
        self.calls.append("erase")
        return {"status": "erase_complete", "output": self.erase_output,
                "backend": "jlink", "erase_range": None}

    def flash(self, firmware_file, file_type='hex', address=None, verbose=False,
              net=None, jlink_script=None, openocd_config=None, run_after=True,
              image_meta=None):
        self.calls.append("flash")
        self.flash_kwargs = {"file_type": file_type, "address": address,
                             "run_after": run_after}
        return {"status": "flash_complete", "output": self.flash_output,
                **self.flash_verdict}

    def reset(self, net, halt=False):
        self.calls.append("reset")
        if self.reset_error:
            raise self.reset_error
        return {"status": "reset_complete"}

    def close(self):
        pass


def run(command, client, args):
    obj = _Obj()
    obj.net_name = NET["name"]
    with patch.object(debug_mod, "_resolve_box_with_username",
                      lambda ctx, box: ("1.2.3.4", "lagerdata")), \
         patch.object(debug_mod, "_get_debug_net", lambda ctx, box, net_name=None: NET), \
         patch.object(debug_mod, "_resolve_debug_scripts", lambda ctx, name, net: (None, None)), \
         patch.object(debug_mod, "_get_service_client", lambda box: client), \
         patch("time.sleep", lambda s: None), \
         note_json_flag():
        return CliRunner().invoke(command, args + ["--box", "mybox"], obj=obj,
                                  catch_exceptions=False)


def one_object(result):
    """stdout is exactly one JSON object, and every stderr line is JSON."""
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, result.stdout
    for line in result.stderr.splitlines():
        if line.strip():
            assert set(json.loads(line)) <= {"error", "warning"}, line
    return json.loads(lines[0])


@pytest.fixture
def image(tmp_path):
    def make(name, data=b":020000040000FA\n:00000001FF\n"):
        path = tmp_path / name
        path.write_bytes(data)
        return str(path), hashlib.sha256(data).hexdigest(), len(data)
    return make


# ---------------------------------------------------------------------------
# flash
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("option,fmt", [("--hex", "hex"), ("--elf", "elf")])
def test_flash_json_names_the_image(image, option, fmt):
    path, sha, size = image(f"fw.{fmt}")
    client = FakeClient()
    result = run(debug_mod.flash, client, [option, path, "--json"])
    assert result.exit_code == 0, result.output
    payload = one_object(result)
    assert CORE_KEYS <= set(payload)
    assert payload["net"] == "debug1"
    assert payload["image_sha256"] == sha
    assert payload["bytes"] == size
    assert payload["format"] == fmt
    assert payload["erased"] is True
    assert payload["erase_range"] is None
    assert payload["halted"] is False
    assert payload["output"] == "Programming done"
    assert isinstance(payload["duration_s"], float) and payload["duration_s"] >= 0
    assert client.calls == ["erase", "flash"]


def test_flash_json_bin_carries_the_address(image):
    path, sha, size = image("fw.bin", b"\x00\x01\x02\x03")
    client = FakeClient()
    result = run(debug_mod.flash, client, ["--bin", f"{path},0x1000", "--json"])
    assert result.exit_code == 0, result.output
    payload = one_object(result)
    assert (payload["format"], payload["bytes"], payload["image_sha256"]) == ("bin", 4, sha)
    assert payload["address"] == 0x1000
    assert client.flash_kwargs is not None and client.flash_kwargs["address"] == 0x1000


def test_flash_json_no_erase_reports_not_erased(image):
    path, _sha, _size = image("fw.hex")
    client = FakeClient()
    result = run(debug_mod.flash, client, ["--hex", path, "--no-erase", "--json"])
    payload = one_object(result)
    assert payload["erased"] is False
    assert "erase_range" not in payload
    assert client.calls == ["flash"]


def test_flash_json_halt(image):
    path, _sha, _size = image("fw.hex")
    client = FakeClient()
    result = run(debug_mod.flash, client, ["--hex", path, "--halt", "--json"])
    payload = one_object(result)
    assert payload["halted"] is True
    assert client.calls[-1] == "reset"


def test_flash_json_failure_is_an_envelope_with_exit_1(image):
    path, _sha, _size = image("fw.hex")
    client = FakeClient(flash_verdict={"programmed": False, "error": "Could not connect to target"},
                        flash_output="Connecting to target...FAILED")
    result = run(debug_mod.flash, client, ["--hex", path, "--json"])
    assert result.exit_code == 1
    assert result.stdout == ""
    error = json.loads(result.stderr.strip().splitlines()[-1])["error"]
    assert error["exit_code"] == 1
    assert error["problem"].startswith("Flash failed:")
    assert "NOT programmed" in error["cause"]
    assert "Connecting to target...FAILED" in error["cause"]


def test_flash_text_output_is_unchanged(image):
    """Without --json nothing new is printed, and no JSON appears."""
    path, _sha, _size = image("fw.hex")
    result = run(debug_mod.flash, FakeClient(), ["--hex", path])
    assert result.exit_code == 0, result.output
    assert "Flashed!" in result.stdout
    assert "Programming done" in result.stdout
    assert "Erasing flash memory..." in result.stderr
    assert "{" not in result.stdout


def test_flash_text_failure_is_unchanged(image):
    path, _sha, _size = image("fw.hex")
    client = FakeClient(flash_verdict={"programmed": False, "error": "Could not connect to target"})
    result = run(debug_mod.flash, client, ["--hex", path])
    assert result.exit_code == 1
    assert "Flash failed:" in result.stderr
    assert "The target was NOT programmed" in result.stderr
    assert '"error"' not in result.stderr


# ---------------------------------------------------------------------------
# erase
# ---------------------------------------------------------------------------

def test_erase_json_keeps_the_box_keys_and_adds_the_core_keys():
    client = FakeClient()
    result = run(debug_mod.erase, client, ["--yes", "--json"])
    assert result.exit_code == 0, result.output
    payload = one_object(result)
    # The box's keys, as erase --json printed them before.
    assert payload["status"] == "erase_complete"
    assert payload["output"] == "Erase completed"
    assert payload["backend"] == "jlink"
    assert "erase_range" in payload
    # The core keys.
    assert CORE_KEYS <= set(payload)
    assert payload["net"] == "debug1"
    assert payload["erased"] is True
    assert payload["image_sha256"] is None and payload["format"] is None
    assert payload["bytes"] is None


# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("halt", [False, True])
def test_reset_json(halt):
    client = FakeClient()
    args = ["--json"] + (["--halt"] if halt else [])
    result = run(debug_mod.reset, client, args)
    assert result.exit_code == 0, result.output
    payload = one_object(result)
    assert CORE_KEYS <= set(payload)
    assert payload["net"] == "debug1"
    assert payload["erased"] is False
    assert payload["image_sha256"] is None
    assert payload["halted"] is halt
    assert client.calls == ["reset"]


def test_reset_json_failure_is_an_envelope_with_exit_1():
    client = FakeClient(reset_error=RuntimeError("400 No debugger connection"))
    result = run(debug_mod.reset, client, ["--json"])
    assert result.exit_code == 1
    assert result.stdout == ""
    error = json.loads(result.stderr.strip().splitlines()[-1])["error"]
    assert error["exit_code"] == 1
    assert "No debugger connection found" in error["problem"]


def test_reset_text_output_is_unchanged():
    result = run(debug_mod.reset, FakeClient(), [])
    assert result.exit_code == 0
    assert result.stdout.strip() == "Reset complete (running, debugger connected)"
    failed = run(debug_mod.reset, FakeClient(reset_error=RuntimeError("boom")), [])
    assert failed.exit_code == 1
    assert failed.stderr.strip() == "Error: boom"
