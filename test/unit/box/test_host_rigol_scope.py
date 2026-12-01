# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Rigol oscilloscopes on a Box whose USB is on a macOS host.

The container asks the host agent to start a Rigol's oscilloscope daemon and
connects to the port it answers with. Covered: the agent's route (behind the
link token, only a Rigol USB address and the capture card forms a net can
name, a missing daemon explained); the container's stand-in end to end
through the agent's real route and the Box's own ``rigol_daemons.ensure``,
with a stand-in daemon that listens on the port it is given (started once,
found again, restarted for a new card, listening on loopback, reachable at
the agent's host name); a scope on the network, and every scope on a Linux
Box, still started in the container; the agent's errors raised as
``RigolDaemonError``; and a daemon left behind by an agent that was killed
being ended at the next start. No scope, daemon build or USB is involved.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import sys
from unittest import mock
from urllib.parse import urlparse

import pytest
from flask import Flask

from lager.host import orphans, scope_rpc, worker
from lager.hostlink import auth, config, protocol, scope_proxy
from lager.measurement.scope import rigol_daemons

ADDRESS = "USB0::0x1AB1::0x0515::MS5A244000001::INSTR"
DS1000Z = "USB0::0x1AB1::0x04CE::DS1ZA170000001::INSTR"
NETWORK = "TCPIP0::10.0.0.5::5555::SOCKET"

STAND_IN = """#!%s
import json, os, socket, time
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind((os.environ.get("LAGER_SCOPE_DATA_BIND", "127.0.0.1"),
               int(os.environ["LAGER_SCOPE_DATA_PORT"])))
listener.listen()
with open(os.environ["STAND_IN_RECORD"], "a") as f:
    f.write(json.dumps({k: os.environ.get(k) for k in (
        "LAGER_SCOPE_SCPI", "LAGER_SCOPE_VIDEO", "LAGER_SCOPE_DATA_BIND")}) + "\\n")
time.sleep(60)
"""


def _started(record):
    if not record.exists():
        return []
    return [json.loads(line) for line in record.read_text().splitlines()]


@pytest.fixture
def env():
    """Whatever the agent's install puts in the environment, put back."""
    with mock.patch.dict(os.environ):
        os.environ.pop("LAGER_HOSTLINK", None)
        os.environ.pop("LAGER_SCOPE_DATA_BIND", None)
        yield


@pytest.fixture
def daemon(tmp_path, monkeypatch, env):
    binary = tmp_path / "bin" / "oscilloscope-daemon"
    binary.parent.mkdir()
    binary.write_text(STAND_IN % sys.executable)
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    record = tmp_path / "started.jsonl"
    monkeypatch.setenv("STAND_IN_RECORD", str(record))
    monkeypatch.setattr(rigol_daemons, "state_dir", lambda: str(tmp_path))
    yield binary, record
    for state in tmp_path.glob("*.json"):
        pid = json.loads(state.read_text()).get("pid")
        if pid:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


def _agent(binary):
    """The agent's guard and the Rigol route, as the worker installs them."""
    endpoint = config.Endpoint(token=config.new_token(), port=1, connect_host="127.0.0.1")
    app = worker.install(scope_rpc.install(Flask("agent"), str(binary)), endpoint)
    headers = {"Authorization": auth.bearer_header(endpoint.token),
               protocol.PROTOCOL_HEADER: str(protocol.PROTOCOL_VERSION)}
    return app.test_client(), headers


class _Linked:
    """The container's view: LAGER_HOSTLINK=1, the relay reaching the agent.

    The relay adds the token; the agent runs in its own process there, with
    no LAGER_HOSTLINK, so the variable is lifted while the agent answers.
    """

    def __init__(self, client, headers, connect_host="127.0.0.1"):
        self.client, self.headers = client, headers
        self.connect_host = connect_host
        self.posts = []

    def post(self, url, json=None, timeout=None):
        self.posts.append(json)
        path = urlparse(url).path
        with mock.patch.dict(os.environ):
            os.environ.pop("LAGER_HOSTLINK", None)
            resp = self.client.post(path, json=json, headers=self.headers)
        return _Response(resp.status_code, resp.get_json())

    def __enter__(self):
        self._patches = [
            mock.patch.dict(os.environ, {"LAGER_HOSTLINK": "1"}),
            mock.patch("requests.post", self.post),
            mock.patch("lager.hostlink.tcp_forward.target_host",
                       lambda endpoint_file=None: self.connect_host),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


class _Response:
    def __init__(self, status, payload, text=""):
        self.status_code, self._payload, self.text = status, payload, text
        self.ok = status < 400

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload


class TestAgentRoute:

    def test_the_route_needs_the_link_token(self, daemon):
        client, headers = _agent(daemon[0])
        for sent in ({protocol.PROTOCOL_HEADER: headers[protocol.PROTOCOL_HEADER]},
                     {**headers, "Authorization": "Bearer wrong"}):
            resp = client.post(scope_rpc.ENSURE_PATH, json={"address": ADDRESS}, headers=sent)
            assert resp.status_code == 401
        assert _started(daemon[1]) == []

    @pytest.mark.parametrize("address", [
        "USB0::0x0699::0x0522::C000001::INSTR",          # not a Rigol
        NETWORK,                                         # no USB needed
        "USB0::0x1AB1::0x0515::../../tmp/x::INSTR",      # not a serial
        "USB0::0x1AB1::0x0515::MS5A244000001::INSTR\n",  # trailing newline
        "ASRL/dev/ttyUSB0::INSTR",
        "", None, 5, ["USB0::0x1AB1::0x0515::X::INSTR"],
    ])
    def test_only_a_rigol_usb_address_is_started(self, daemon, address):
        client, headers = _agent(daemon[0])
        with mock.patch.object(rigol_daemons, "ensure") as ensure:
            resp = client.post(scope_rpc.ENSURE_PATH, json={"address": address},
                               headers=headers)
        assert resp.status_code == 400
        assert resp.get_json()["code"] == protocol.ERR_BAD_REQUEST
        ensure.assert_not_called()

    @pytest.mark.parametrize("video", [
        "/etc/passwd", "/dev/sda", "usb:1-2; reboot", "usb:../1-2", "screen ", 5, ["screen"],
    ])
    def test_only_a_capture_card_a_net_can_name_is_passed_on(self, daemon, video):
        client, headers = _agent(daemon[0])
        with mock.patch.object(rigol_daemons, "ensure") as ensure:
            resp = client.post(scope_rpc.ENSURE_PATH,
                               json={"address": ADDRESS, "video": video}, headers=headers)
        assert resp.status_code == 400
        ensure.assert_not_called()

    @pytest.mark.parametrize("video", [None, "usb:1-2", "usb:3-1.4.2", "/dev/video0", "screen"])
    def test_every_capture_card_form_a_net_names_is_accepted(self, daemon, video):
        client, headers = _agent(daemon[0])
        with mock.patch.object(rigol_daemons, "ensure",
                               return_value="ws://127.0.0.1:41234/") as ensure:
            resp = client.post(scope_rpc.ENSURE_PATH,
                               json={"address": ADDRESS, "video": video}, headers=headers)
        assert resp.status_code == 200
        assert resp.get_json() == {"port": 41234}
        ensure.assert_called_once_with(ADDRESS, video)

    def test_a_mac_without_the_daemon_is_told_how_to_build_it(self, daemon, tmp_path):
        client, headers = _agent(tmp_path / "missing" / "oscilloscope-daemon")
        resp = client.post(scope_rpc.ENSURE_PATH, json={"address": ADDRESS}, headers=headers)
        assert resp.status_code == 500
        assert "lager install" in resp.get_json()["error"]
        assert _started(daemon[1]) == []

    def test_a_daemon_that_did_not_start_is_reported_as_it_is(self, daemon):
        client, headers = _agent(daemon[0])
        failure = rigol_daemons.RigolDaemonError("the scope did not open; see x.log")
        with mock.patch.object(rigol_daemons, "ensure", side_effect=failure):
            resp = client.post(scope_rpc.ENSURE_PATH, json={"address": ADDRESS},
                               headers=headers)
        assert resp.status_code == 500
        assert resp.get_json() == {"error": "the scope did not open; see x.log",
                                   "type": "RigolDaemonError"}

    def test_any_other_failure_keeps_its_detail_in_the_agent_s_log(self, daemon):
        client, headers = _agent(daemon[0])
        with mock.patch.object(rigol_daemons, "ensure",
                               side_effect=OSError("/private/secret/path: denied")):
            resp = client.post(scope_rpc.ENSURE_PATH, json={"address": ADDRESS},
                               headers=headers)
        assert resp.status_code == 500
        assert resp.get_json() == {"error": scope_rpc.UNEXPECTED, "type": "RigolDaemonError"}

    def test_the_daemons_listen_on_this_mac_only(self, daemon):
        os.environ["LAGER_SCOPE_DATA_BIND"] = "0.0.0.0"
        scope_rpc.install(Flask("agent"), str(daemon[0]))
        assert os.environ["LAGER_SCOPE_DATA_BIND"] == "127.0.0.1"
        assert os.environ[rigol_daemons.DAEMON_BINARY_ENV] == str(daemon[0])


class TestThroughTheAgent:

    def test_the_container_gets_the_agent_s_daemon(self, daemon):
        binary, record = daemon
        with _Linked(*_agent(binary), connect_host="host.docker.internal") as link:
            url = rigol_daemons.ensure(ADDRESS, None)
        parsed = urlparse(url)
        assert parsed.scheme == "ws" and parsed.path == "/"
        assert parsed.hostname == "host.docker.internal"
        assert link.posts == [{"address": ADDRESS, "video": None}]
        assert _started(record) == [{"LAGER_SCOPE_SCPI": ADDRESS, "LAGER_SCOPE_VIDEO": None,
                                     "LAGER_SCOPE_DATA_BIND": "127.0.0.1"}]
        with socket.create_connection(("127.0.0.1", parsed.port), timeout=2):
            pass

    def test_found_again_and_restarted_for_a_new_card(self, daemon):
        binary, record = daemon
        with _Linked(*_agent(binary)):
            first = rigol_daemons.ensure(ADDRESS, None)
            again = rigol_daemons.ensure(ADDRESS, None)
            with_card = rigol_daemons.ensure(ADDRESS, "usb:1-2")
        assert first == again
        assert with_card != first
        assert [s["LAGER_SCOPE_VIDEO"] for s in _started(record)] == [None, "usb:1-2"]

    def test_a_ds1000z_through_routing(self, daemon):
        from lager.measurement.scope import routing

        binary, record = daemon
        rec = {"name": "scope1", "role": "scope", "instrument": "Rigol_DS1000Z",
               "address": DS1000Z}
        with _Linked(*_agent(binary)):
            url = routing.daemon_url_for(rec)
        assert urlparse(url).port
        assert _started(record)[0]["LAGER_SCOPE_SCPI"] == DS1000Z

    def test_a_scope_on_the_network_is_still_started_in_the_container(self, daemon):
        binary, record = daemon
        os.environ[rigol_daemons.DAEMON_BINARY_ENV] = str(binary)
        with _Linked(*_agent(binary)) as link:
            url = rigol_daemons.ensure(NETWORK, None)
        assert link.posts == []
        assert urlparse(url).hostname == "127.0.0.1"
        assert _started(record)[0]["LAGER_SCOPE_SCPI"] == NETWORK

    def test_a_linux_box_starts_every_scope_itself(self, daemon):
        binary, record = daemon
        os.environ[rigol_daemons.DAEMON_BINARY_ENV] = str(binary)
        with mock.patch.object(scope_proxy, "ensure") as on_host:
            url = rigol_daemons.ensure(ADDRESS, None)
        on_host.assert_not_called()
        assert urlparse(url).hostname == "127.0.0.1"
        assert _started(record)[0]["LAGER_SCOPE_SCPI"] == ADDRESS

    def test_the_switch_is_off_unless_set_to_1(self, env):
        for value in (None, "", "0", "true", "yes"):
            if value is None:
                os.environ.pop("LAGER_HOSTLINK", None)
            else:
                os.environ["LAGER_HOSTLINK"] = value
            assert not rigol_daemons._on_host(ADDRESS), value
        os.environ["LAGER_HOSTLINK"] = "1"
        assert rigol_daemons._on_host(ADDRESS)
        assert not rigol_daemons._on_host(NETWORK)


class TestContainerErrors:

    def _ensure(self, response=None, raises=None):
        def post(url, json=None, timeout=None):
            if raises:
                raise raises
            return response

        with mock.patch.dict(os.environ, {"LAGER_HOSTLINK": "1"}), \
                mock.patch("requests.post", post), \
                pytest.raises(rigol_daemons.RigolDaemonError) as caught:
            rigol_daemons.ensure(ADDRESS, None)
        return str(caught.value)

    def test_the_agent_s_reason_is_raised(self, env):
        message = self._ensure(_Response(500, {"error": "the scope did not open; see x.log",
                                               "type": "RigolDaemonError"}))
        assert message == "the scope did not open; see x.log"

    def test_an_unreachable_agent(self, env):
        import requests

        message = self._ensure(raises=requests.ConnectionError("refused"))
        assert "host agent" in message and ADDRESS in message

    @pytest.mark.parametrize("payload", [{}, {"port": "41234"}, {"port": 0},
                                         {"port": 70000}, {"port": True}, None, ["x"]])
    def test_an_answer_without_a_port(self, env, payload):
        message = self._ensure(_Response(200, payload))
        assert "did not start" in message


class TestLeftBehind:

    def test_a_daemon_of_an_agent_that_was_killed_is_ended_at_the_next_start(self):
        binary = "/Users/me/Library/Application Support/Lager/host/bin/oscilloscope-daemon"
        listing = "\n".join([
            "  101     1   501 %s" % binary,                # a Rigol's, orphaned
            "  102   100   501 %s" % binary,                # a running agent's child
            "  103     1   502 %s" % binary,                # another user's
            "  104     1   501 /usr/local/bin/oscilloscope-daemon",
        ])
        assert orphans.find_stale([binary], listing=listing, uid=501, own_pid=1) == [101]


class TestStateFolder:
    """macOS refuses a Unix socket path over 104 bytes, and the per-user
    temp folder launchd gives the agent is long enough to pass it."""

    def test_the_longest_socket_path_fits(self):
        serial = "S" * 32
        address = "USB10::0x1AB1::0x0515::%s::INSTR" % serial
        assert rigol_daemons.is_usb_address(address)
        assert not rigol_daemons.is_usb_address(address.replace(serial, serial + "S"))
        folder = os.path.join("/tmp", "lager-scope-%d" % (2 ** 32 - 1))
        socket_path = os.path.join(folder, rigol_daemons._slug(address) + ".sock")
        assert len(socket_path.encode()) < 104

    def test_made_for_this_user_only(self, tmp_path):
        folder = scope_rpc.private_state_dir(str(tmp_path))
        info = os.lstat(folder)
        assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
        assert info.st_mode & 0o777 == 0o700
        assert scope_rpc.private_state_dir(str(tmp_path)) == folder

    def test_one_others_can_write_to_is_refused(self, tmp_path):
        folder = tmp_path / ("lager-scope-%d" % os.getuid())
        folder.mkdir()
        folder.chmod(0o777)
        with pytest.raises(rigol_daemons.RigolDaemonError, match="only this user"):
            scope_rpc.private_state_dir(str(tmp_path))

    def test_a_link_in_its_place_is_refused(self, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (tmp_path / ("lager-scope-%d" % os.getuid())).symlink_to(elsewhere)
        with pytest.raises(rigol_daemons.RigolDaemonError):
            scope_rpc.private_state_dir(str(tmp_path))

    def test_the_agent_uses_it(self, env):
        from lager import hardware_service

        installed = {}
        noop = mock.Mock()
        endpoint = config.Endpoint(token=config.new_token(), port=1, connect_host="127.0.0.1")
        with mock.patch.object(hardware_service, "app", Flask("stand-in")), \
                mock.patch.object(worker.sys, "platform", "linux"), \
                mock.patch("lager.host.debug_rpc.install", noop), \
                mock.patch("lager.host.usb_rpc.install", noop), \
                mock.patch("lager.host.net_rpc.install", noop), \
                mock.patch("lager.host.serial_rpc.install", noop), \
                mock.patch("lager.host.scope_rpc.install",
                           lambda app, binary, state_dir: installed.update(
                               binary=binary, state_dir=state_dir)), \
                mock.patch.dict(os.environ, {scope_rpc.HOST_DAEMON_ENV: "/x/oscilloscope-daemon"}):
            worker.create_app(endpoint)
        assert installed == {"binary": "/x/oscilloscope-daemon",
                             "state_dir": scope_rpc.private_state_dir}

    def test_the_box_keeps_its_own_folder_unless_given_one(self, env):
        before = rigol_daemons.state_dir
        scope_rpc.install(Flask("agent"))
        assert rigol_daemons.state_dir is before


def test_state_files_stay_in_the_state_folder(tmp_path):
    """The address is slugged before it names a file; the containment check
    refuses anything that would still leave the folder."""
    with mock.patch.object(rigol_daemons, "state_dir", return_value=str(tmp_path)):
        paths = rigol_daemons._paths(ADDRESS)
        assert {os.path.dirname(p) for p in paths.values()} == {str(tmp_path)}
        with mock.patch.object(rigol_daemons, "_slug", return_value="../escaped"), \
                pytest.raises(rigol_daemons.RigolDaemonError):
            rigol_daemons._paths(ADDRESS)
