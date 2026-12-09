# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for lager.pause() — the interactive script breakpoint.

box/lager/breakpoint.py is pure stdlib, so we load it standalone (bypassing
lager/__init__.py and its hardware-only transitive imports) and point its
PROCESS_DIR_BASE at a tmp dir.

Covered:
  - _enabled() honours the LAGER_BREAKPOINTS off-switch
  - _resolve_timeout() precedence: arg > env > default
  - pause() is a safe no-op outside `lager python` (no LAGER_PROCESS_ID)
  - pause() no-ops when disabled, writing nothing
  - a resume marker unblocks pause() and the coordination files are cleaned up
  - pause() auto-resumes after its timeout
  - breakpoint.json carries the caller location + label
  - a failed breakpoint.json write stops the interactive console and removes the file
"""

from __future__ import annotations

import os
import sys
import json
import time
import socket
import threading
import importlib.util

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_BP_PATH = os.path.abspath(
    os.path.join(_HERE, "..", "..", "..", "box", "lager", "breakpoint.py")
)
_spec = importlib.util.spec_from_file_location("lager_breakpoint_under_test", _BP_PATH)
bp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bp)

PID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(bp, "_POLL_INTERVAL", 0.01)
    monkeypatch.delenv("LAGER_BREAKPOINTS", raising=False)
    monkeypatch.delenv("LAGER_BREAKPOINT_TIMEOUT", raising=False)
    monkeypatch.delenv("LAGER_RUNNABLE", raising=False)


@pytest.mark.parametrize(
    "val,expected",
    [("off", False), ("0", False), ("false", False), ("no", False),
     ("OFF", False), ("1", True), ("on", True), ("", True)],
)
def test_enabled(monkeypatch, val, expected):
    monkeypatch.setenv("LAGER_BREAKPOINTS", val)
    assert bp._enabled() is expected


def test_enabled_when_unset(monkeypatch):
    monkeypatch.delenv("LAGER_BREAKPOINTS", raising=False)
    assert bp._enabled() is True


def test_resolve_timeout_precedence(monkeypatch):
    monkeypatch.delenv("LAGER_BREAKPOINT_TIMEOUT", raising=False)
    assert bp._resolve_timeout(None) == bp.DEFAULT_TIMEOUT
    assert bp._resolve_timeout(10) == 10          # arg wins
    monkeypatch.setenv("LAGER_BREAKPOINT_TIMEOUT", "42")
    assert bp._resolve_timeout(None) == 42         # env over default
    assert bp._resolve_timeout(7) == 7             # arg still wins
    monkeypatch.setenv("LAGER_BREAKPOINT_TIMEOUT", "not-an-int")
    assert bp._resolve_timeout(None) == bp.DEFAULT_TIMEOUT


def test_resolve_timeout_coercion(monkeypatch):
    monkeypatch.delenv("LAGER_BREAKPOINT_TIMEOUT", raising=False)
    assert bp._resolve_timeout("10") == 10                      # numeric string → int
    assert bp._resolve_timeout(0.3) == 0.3                      # float preserved (not truncated)
    assert bp._resolve_timeout("0.5") == 0.5                    # fractional string → float
    assert bp._resolve_timeout("garbage") == bp.DEFAULT_TIMEOUT # non-numeric → default
    assert bp._resolve_timeout(0) == 0                          # 0 (block-forever) preserved


def test_resolve_timeout_bool_falls_back_to_default(monkeypatch):
    # bool is an int subclass: True would otherwise become a 1 s timeout and
    # False would mean "block forever".
    monkeypatch.delenv("LAGER_BREAKPOINT_TIMEOUT", raising=False)
    assert bp._resolve_timeout(True) == bp.DEFAULT_TIMEOUT
    assert bp._resolve_timeout(False) == bp.DEFAULT_TIMEOUT


@pytest.mark.parametrize("value", [
    float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", "NaN",
])
def test_resolve_timeout_non_finite_falls_back(monkeypatch, value):
    # A nan deadline never compares as reached, so the pause blocked forever.
    monkeypatch.delenv("LAGER_BREAKPOINT_TIMEOUT", raising=False)
    assert bp._resolve_timeout(value) == bp.DEFAULT_TIMEOUT
    monkeypatch.setenv("LAGER_BREAKPOINT_TIMEOUT", str(value))
    assert bp._resolve_timeout(None) == bp.DEFAULT_TIMEOUT


def test_noop_without_process_id(monkeypatch):
    monkeypatch.delenv("LAGER_PROCESS_ID", raising=False)
    # Must return promptly and not raise even with a long timeout.
    start = time.monotonic()
    bp.pause("x", timeout=999)
    assert time.monotonic() - start < 1


def test_noop_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "PROCESS_DIR_BASE", str(tmp_path))
    monkeypatch.setenv("LAGER_PROCESS_ID", PID)
    monkeypatch.setenv("LAGER_BREAKPOINTS", "off")
    start = time.monotonic()
    bp.pause("x", timeout=999)
    assert time.monotonic() - start < 1
    assert not (tmp_path / PID).exists()  # wrote nothing


def test_resume_marker_unblocks_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "PROCESS_DIR_BASE", str(tmp_path))
    monkeypatch.setenv("LAGER_PROCESS_ID", PID)
    proc_dir = tmp_path / PID
    captured = {}

    def writer():
        state = proc_dir / "breakpoint.json"
        for _ in range(500):
            if state.exists():
                captured.update(json.loads(state.read_text()))
                break
            time.sleep(0.005)
        (proc_dir / "resume").write_text("1")

    t = threading.Thread(target=writer)
    t.start()
    start = time.monotonic()
    bp.pause("check DUT", timeout=10)  # writer resumes well before 10s
    elapsed = time.monotonic() - start
    t.join(timeout=2)

    assert elapsed < 5
    assert captured.get("paused") is True
    assert captured.get("label") == "check DUT"
    assert captured.get("file", "").endswith("test_breakpoint_pause.py")
    assert isinstance(captured.get("line"), int)
    assert captured.get("console_port") is None
    # coordination files removed on resume
    assert not (proc_dir / "breakpoint.json").exists()
    assert not (proc_dir / "resume").exists()


def test_breakpoint_file_uses_runnable_name(tmp_path, monkeypatch):
    """The banner/state report the invoked script name (LAGER_RUNNABLE), not the
    box's opaque temp filename."""
    monkeypatch.setattr(bp, "PROCESS_DIR_BASE", str(tmp_path))
    monkeypatch.setenv("LAGER_PROCESS_ID", PID)
    monkeypatch.setenv("LAGER_RUNNABLE", "my_test.py")
    proc_dir = tmp_path / PID
    captured = {}

    def writer():
        state = proc_dir / "breakpoint.json"
        for _ in range(500):
            if state.exists():
                captured.update(json.loads(state.read_text()))
                break
            time.sleep(0.005)
        (proc_dir / "resume").write_text("1")

    t = threading.Thread(target=writer)
    t.start()
    bp.pause("x", timeout=10)
    t.join(timeout=2)

    assert captured.get("file") == "my_test.py"


def test_auto_resume_on_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(bp, "PROCESS_DIR_BASE", str(tmp_path))
    monkeypatch.setenv("LAGER_PROCESS_ID", PID)
    proc_dir = tmp_path / PID
    start = time.monotonic()
    bp.pause("x", timeout=0.3)
    elapsed = time.monotonic() - start
    assert 0.2 <= elapsed < 5
    assert not (proc_dir / "breakpoint.json").exists()
    assert not (proc_dir / "resume").exists()


def test_stale_resume_marker_is_cleared(tmp_path, monkeypatch):
    """A leftover resume marker from a prior breakpoint must not auto-skip."""
    monkeypatch.setattr(bp, "PROCESS_DIR_BASE", str(tmp_path))
    monkeypatch.setenv("LAGER_PROCESS_ID", PID)
    proc_dir = tmp_path / PID
    proc_dir.mkdir(parents=True)
    (proc_dir / "resume").write_text("1")  # stale

    start = time.monotonic()
    bp.pause("x", timeout=0.3)  # should auto-resume on timeout, not the stale marker
    assert time.monotonic() - start >= 0.2


def test_interactive_console_evaluates_script_state(monkeypatch):
    """End-to-end proof the interactive console can read the paused script's
    namespace, run statements, and survive errors — all over the socket."""
    monkeypatch.setattr(bp, "CONSOLE_PORT_RANGE", range(8401, 8411))
    # Pin the default excepthook: another test module importing the real lager
    # package installs lager_excepthook globally, and InteractiveConsole routes
    # tracebacks through a non-default sys.excepthook. On the box that's fine
    # (LAGER_HOST_MODULE_FOLDER is set); here it isn't, so keep the test isolated.
    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)
    ns = {"measurements": {"vbat": 3.71, "cycle": 3}, "x": 42}
    console = bp._SocketConsole(ns)
    port = console.start()
    assert port is not None, "console failed to bind a port"

    conn = None
    try:
        conn = socket.create_connection(("127.0.0.1", port), timeout=5)
        conn.settimeout(0.5)

        def recv_until(needle, timeout=5):
            buf = ""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                if needle in buf:
                    return buf
            raise AssertionError(f"never saw {needle!r}; got: {buf!r}")

        recv_until(">>>")  # banner + first prompt

        # Read a variable from the paused script's namespace
        conn.sendall(b"measurements\n")
        out = recv_until("'cycle'")
        assert "'vbat': 3.71" in out and "'cycle': 3" in out

        # Compute on a script local
        conn.sendall(b"x * 2\n")
        assert "84" in recv_until("84")

        # Statement then read it back
        conn.sendall(b"z = x + 1\n")
        recv_until(">>>")
        conn.sendall(b"z\n")
        assert "43" in recv_until("43")

        # An error is reported, not fatal — console keeps working
        conn.sendall(b"does_not_exist\n")
        assert "NameError" in recv_until("NameError")
        conn.sendall(b"1 + 1\n")
        assert "2" in recv_until("2")
    finally:
        if conn is not None:
            conn.close()
        console.stop()


def test_failed_state_write_stops_console_and_removes_state(tmp_path, monkeypatch):
    """A label json cannot encode makes the breakpoint.json write fail after
    the interactive console is already listening. pause() reports the error
    and lets the script continue, so the console must be shut down and the
    half-written breakpoint.json removed: otherwise the script's namespace
    stays served on a socket for the rest of the run, and the status endpoint
    reads a truncated file."""
    monkeypatch.setattr(bp, "PROCESS_DIR_BASE", str(tmp_path))
    monkeypatch.setattr(bp, "CONSOLE_PORT_RANGE", range(8411, 8421))
    monkeypatch.setenv("LAGER_PROCESS_ID", PID)

    started = []
    real_start = bp._SocketConsole.start

    def tracking_start(self):
        started.append(self)
        return real_start(self)

    monkeypatch.setattr(bp._SocketConsole, "start", tracking_start)

    bp.pause(object(), timeout=0.1, interactive=True)  # label is not JSON

    assert len(started) == 1
    console = started[0]
    assert console.port is not None, "console failed to bind a port"
    try:
        assert console._stop.is_set(), "console left serving after a failed pause"
        # The serve thread notices the closed listener within its 0.5s accept
        # poll; once it has exited, nothing is listening on the port.
        console._thread.join(timeout=5)
        assert not console._thread.is_alive()
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", console.port), timeout=1).close()
        assert not (tmp_path / PID / "breakpoint.json").exists()
    finally:
        console.stop()
