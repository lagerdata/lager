"""A box reply that is not a JSON object (an array, a string, null) ends each
command with a message instead of a traceback.

Covers ``lager uart`` net listing, ``lager python`` downloads, the
``lager ble-sniffer`` download, ``lager binaries list/remove``, the box lock
check, and ``lager gpi --wait-for`` with a null elapsed time. No box, no
network: ``requests`` is replaced with canned responses.
"""

from __future__ import annotations

import importlib
from unittest.mock import patch

import click
import pytest
import requests
from click.testing import CliRunner

BOX_IP = "1.2.3.4"
NON_OBJECTS = [[1, 2], "text", None]


class _Resp:
    """A response whose body decodes to ``payload``."""

    def __init__(self, status_code, payload, text="body text"):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = {}

    def json(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _no_gateway(monkeypatch):
    box_storage = importlib.import_module("cli.box_storage")
    monkeypatch.setattr(box_storage, "_check_gateway", lambda resp, ip, **k: resp)
    gateway_auth = importlib.import_module("cli.gateway_auth")
    monkeypatch.setattr(gateway_auth, "auth_headers_for_box", lambda ip: {})


# uart: the net list
@pytest.mark.parametrize("payload", NON_OBJECTS + [{"nets": "x"}])
def test_uart_net_list_not_an_object(monkeypatch, capsys, payload):
    uart = importlib.import_module("cli.commands.communication.uart")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, payload))
    assert uart._fetch_uart_nets(None, BOX_IP) == []
    err = capsys.readouterr().err
    assert f"The box at {BOX_IP}:9000 did not return its nets" in err


def test_uart_net_list_object_is_unchanged(monkeypatch):
    uart = importlib.import_module("cli.commands.communication.uart")
    nets = [{"name": "u1", "role": "uart"}]
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, {"nets": nets}))
    assert uart._fetch_uart_nets(None, BOX_IP) == nets


# python: a failed download
class _Session:
    def __init__(self, resp):
        self.resp = resp

    def download_file(self, box, path):
        return self.resp


@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_python_download_error_not_an_object(capsys, tmp_path, payload):
    python = importlib.import_module("cli.commands.development.python")
    ok = python._download_one(_Session(_Resp(500, payload, text="boom")),
                              BOX_IP, "/tmp/x", str(tmp_path / "x"))
    assert ok is False
    assert "Failed to download /tmp/x: HTTP 500 - boom" in capsys.readouterr().err


@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_python_download_404_not_an_object(capsys, tmp_path, payload):
    python = importlib.import_module("cli.commands.development.python")
    ok = python._download_one(_Session(_Resp(404, payload)),
                              BOX_IP, "/tmp/x", str(tmp_path / "x"))
    assert ok is False
    assert "no download-file endpoint" in capsys.readouterr().err


def test_python_download_404_error_object_is_unchanged(capsys, tmp_path):
    python = importlib.import_module("cli.commands.development.python")
    python._download_one(_Session(_Resp(404, {"error": "no such file"})),
                         BOX_IP, "/tmp/x", str(tmp_path / "x"))
    assert "Failed to download /tmp/x: no such file" in capsys.readouterr().err


# ble-sniffer: a failed download
@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_ble_sniffer_download_error_not_an_object(monkeypatch, payload):
    ble = importlib.import_module("cli.commands.communication.ble_sniffer")
    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _Resp(500, payload, text="boom"))
    with pytest.raises(click.ClickException) as exc:
        ble._download(BOX_IP, "/tmp/lager-output/a.pcap")
    assert exc.value.message == "Download of /tmp/lager-output/a.pcap failed: HTTP 500 boom"


# binaries list / remove
@pytest.fixture
def binaries_mod():
    mod = importlib.import_module("cli.commands.utility.binaries")
    with patch.object(mod, "resolve_and_validate_box", return_value=BOX_IP):
        yield mod


@pytest.mark.parametrize("payload", NON_OBJECTS + [{"binaries": "x"}])
def test_binaries_list_not_an_object(binaries_mod, payload):
    with patch.object(binaries_mod.requests, "get",
                      lambda *a, **k: _Resp(200, payload)):
        result = CliRunner().invoke(binaries_mod.binaries,
                                    ["list", "--box", "mybox"])
    assert result.exit_code != 0
    assert f"the box at {BOX_IP} did not return its binaries list" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("payload", NON_OBJECTS + [{"binaries": ["tool_a"]}])
def test_binaries_remove_precheck_not_an_object(binaries_mod, payload):
    posts = []

    def fake_post(url, json=None, timeout=None, headers=None):
        posts.append(json)
        return _Resp(200, {"success": True})

    with patch.object(binaries_mod.requests, "get",
                      lambda *a, **k: _Resp(200, payload)), \
         patch.object(binaries_mod.requests, "post", fake_post):
        result = CliRunner().invoke(binaries_mod.binaries,
                                    ["remove", "tool_a", "--box", "mybox", "--yes"])
    # An unreadable list skips the pre-check; the remove endpoint decides.
    assert result.exit_code == 0, result.output
    assert posts == [{"name": "tool_a"}]


def test_binaries_remove_precheck_still_refuses_unknown(binaries_mod):
    with patch.object(binaries_mod.requests, "get",
                      lambda *a, **k: _Resp(200, {"binaries": [{"name": "other"}]})), \
         patch.object(binaries_mod.requests, "post",
                      side_effect=AssertionError("must not remove")):
        result = CliRunner().invoke(binaries_mod.binaries,
                                    ["remove", "tool_a", "--box", "mybox", "--yes"])
    assert result.exit_code == 1
    assert "Binary 'tool_a' not found" in result.output


# the box lock check
@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_lock_check_not_an_object_is_skipped(monkeypatch, payload):
    box_storage = importlib.import_module("cli.box_storage")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, payload))
    box_storage._check_box_lock(BOX_IP, "box1")  # must not raise


# gpi --wait-for with a null elapsed time
def test_gpi_wait_for_null_elapsed(monkeypatch):
    gpi = importlib.import_module("cli.commands.measurement.gpi")
    monkeypatch.setattr(gpi, "resolve_box_locked", lambda ctx, box, cmd: BOX_IP)
    monkeypatch.setattr(gpi, "validate_net_exists",
                        lambda ctx, ip, net, role: {"name": net})
    monkeypatch.setattr(gpi, "post_net_command",
                        lambda *a, **k: {"value": None})
    result = CliRunner().invoke(gpi.gpi, ["g1", "--box", "b", "--wait-for", "high"])
    assert result.exit_code != 0
    assert "box returned no elapsed time reading for net 'g1'" in result.output
    assert not isinstance(result.exception, TypeError)


def test_gpi_wait_for_elapsed_is_unchanged(monkeypatch):
    gpi = importlib.import_module("cli.commands.measurement.gpi")
    monkeypatch.setattr(gpi, "resolve_box_locked", lambda ctx, box, cmd: BOX_IP)
    monkeypatch.setattr(gpi, "validate_net_exists",
                        lambda ctx, ip, net, role: {"name": net})
    monkeypatch.setattr(gpi, "post_net_command",
                        lambda *a, **k: {"value": 0.5})
    result = CliRunner().invoke(gpi.gpi, ["g1", "--box", "b", "--wait-for", "high"])
    assert result.exit_code == 0, result.output
    assert "reached level high in 0.5000s" in result.output


# the lock acquire and release paths
@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_acquire_lock_non_object_200_is_acquired(monkeypatch, payload):
    box_storage = importlib.import_module("cli.box_storage")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, payload))
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(200, payload))
    state, _data = box_storage.acquire_box_lock(BOX_IP, "box1", "me", quiet=True)
    assert state == "acquired"


@pytest.mark.parametrize("payload", NON_OBJECTS + [{"lock": "x"}])
def test_acquire_lock_non_object_409_exits_locked(monkeypatch, payload):
    box_storage = importlib.import_module("cli.box_storage")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, {}))
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(409, payload))
    with pytest.raises((SystemExit, click.exceptions.Exit)):
        box_storage.acquire_box_lock(BOX_IP, "box1", "me", quiet=True)


@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_release_lock_non_object_reply_warns(monkeypatch, capsys, payload):
    box_storage = importlib.import_module("cli.box_storage")
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _Resp(403, payload, text="refused"))
    assert box_storage.release_box_lock(BOX_IP, "me", quiet=False) is False
    assert f"Failed to release lock on {BOX_IP} (HTTP 403): refused" in capsys.readouterr().err


# supply and battery: a 200 reply that is not an object
@pytest.mark.parametrize("module", ["supply", "battery"])
@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_power_backend_non_object_reply_exits(monkeypatch, capsys, module, payload):
    mod = importlib.import_module(f"cli.commands.power.{module}")
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(200, payload))
    with pytest.raises(SystemExit) as exc:
        mod._run_backend(None, BOX_IP, "state", netname="n1")
    assert exc.value.code == 1
    assert "not a JSON object (HTTP 200)" in capsys.readouterr().err


@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_battery_command_request_non_object_reply_is_an_error(monkeypatch, payload):
    battery = importlib.import_module("cli.commands.power.battery")
    box_storage = importlib.import_module("cli.box_storage")
    errors = importlib.import_module("cli.errors")
    monkeypatch.setattr(box_storage, "resolve_and_validate_box", lambda ctx, box: BOX_IP)
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(200, payload))
    with pytest.raises(errors.LagerError) as exc:
        battery._battery_command_request(None, "b", "model-export", netname="n1")
    assert f"The box at {BOX_IP} sent a battery reply that is not a JSON object" in str(exc.value)


@pytest.mark.parametrize("payload", [[1, 2], "text", None, 5])
def test_battery_command_request_error_field_not_a_string(monkeypatch, payload):
    battery = importlib.import_module("cli.commands.power.battery")
    box_storage = importlib.import_module("cli.box_storage")
    errors = importlib.import_module("cli.errors")
    monkeypatch.setattr(box_storage, "resolve_and_validate_box", lambda ctx, box: BOX_IP)
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _Resp(400, {"error": payload}))
    with pytest.raises(errors.LagerError) as exc:
        battery._battery_command_request(None, "b", "model-export", netname="n1")
    assert "returned HTTP 400" in str(exc.value)


# lager hello: a /status reply that is not an object reads as an unknown version
@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_hello_non_object_status_reply(monkeypatch, payload):
    hello = importlib.import_module("cli.commands.box.hello")
    monkeypatch.setattr(hello, "resolve_and_validate_box_with_name",
                        lambda ctx, box, read_only=False: (BOX_IP, "box1"))
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, payload))
    result = CliRunner().invoke(hello.hello, ["--box", "box1"])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert "Version: " in result.output
    assert "Traceback" not in result.output


# lager python --detach: the launch reply is not an object
class _DetachSession:
    def __init__(self, payload):
        self.payload = payload
        self.run_id = None

    def run_python(self, box, files, run_id=None):
        self.run_id = run_id
        return _Resp(200, self.payload)


class _DetachObj:
    debug = False

    def __init__(self, session):
        self.session = session

    def get_session_for_box(self, box, box_name=None):
        return self.session


@pytest.mark.parametrize("payload", NON_OBJECTS)
def test_python_detach_non_object_reply_uses_the_minted_id(tmp_path, monkeypatch, capsys, payload):
    python = importlib.import_module("cli.commands.development.python")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAGER_CONFIG_FILE_DIR", str(tmp_path))
    script = tmp_path / "t.py"
    script.write_text('print("hello")\n')
    session = _DetachSession(payload)
    ctx = click.Context(click.Command("python"), obj=_DetachObj(session))
    with ctx:
        try:
            python.run_python_internal(
                ctx, str(script), BOX_IP, [], [], False, True, False, "SIGTERM",
                0, True, (), None, (), extra_files=[], watch_stdin_resume=False)
        except SystemExit as exc:
            assert exc.code in (0, None), capsys.readouterr()
    out = capsys.readouterr().out
    assert f"Process detached (Process ID: {session.run_id})" in out
    assert f"lager python --kill {session.run_id} --box {BOX_IP}" in out
