# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
BLE and BluFi on a Box whose Bluetooth is on a macOS host.

The container forwards /ble/command and /blufi/command to the host agent,
which answers with the Box's own handlers on the Mac's adapter. Covered:
how a Mac addresses a device (its macOS UUID; a XX:XX:XX:XX:XX:XX address
refused with the reason) and the Mac's reasons for a failure (permission,
Bluetooth off, pairing), and that a Linux Box keeps its own; the handlers'
request bodies answered the same way through handle_command; the routes'
LAGER_HOSTLINK switch (off unless 1) and the container's forwarder (the
agent's answer and status passed back, an unreachable or silent agent as
502); the agent's routes (behind the link token, the handlers' own action
lists, the Mac's checks); the installer's Bluetooth packages pinned as the
Box image pins them. No Bluetooth adapter or bleak call is involved.
"""
from __future__ import annotations

import os
import re
from unittest import mock

import pytest
from flask import Flask

from lager.host import ble_rpc, darwin_ble, worker
from lager.hostlink import auth, ble_proxy, config, protocol
from lager.http_handlers import ble, blufi

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
DEVICE = "6A754294-568C-8709-D27B-AF002F648EBF"


@pytest.fixture
def restored():
    with mock.patch.dict(ble.__dict__), mock.patch.dict(blufi.__dict__):
        yield


@pytest.fixture
def no_hostlink():
    env = {k: v for k, v in os.environ.items() if k != "LAGER_HOSTLINK"}
    with mock.patch.dict(os.environ, env, clear=True):
        yield


class TestAddresses:

    def test_a_device_is_its_macos_uuid(self):
        assert darwin_ble.require_address({"address": DEVICE}) == DEVICE
        assert darwin_ble.require_address({"address": DEVICE.lower()}) == DEVICE

    @pytest.mark.parametrize("address", ["00:11:22:33:44:55", "AA-BB-CC-DD-EE-FF"])
    def test_a_bluetooth_address_is_refused_with_the_reason(self, address):
        with pytest.raises(ValueError, match="macOS does not show Bluetooth addresses") as caught:
            darwin_ble.require_address({"address": address})
        assert "lager ble scan" in str(caught.value) and address in str(caught.value)

    @pytest.mark.parametrize("address", ["", None, 5, "not-an-address", DEVICE + "0",
                                         DEVICE.replace("-", ""), DEVICE + "\n"])
    def test_anything_else_is_refused(self, address):
        with pytest.raises(ValueError, match="UUID from `lager ble scan`"):
            darwin_ble.require_address({"address": address})

    def test_a_linux_box_still_takes_only_bluetooth_addresses(self):
        assert ble._require_address({"address": "00:11:22:33:44:55"}) == "00:11:22:33:44:55"
        with pytest.raises(ValueError, match="XX:XX:XX:XX:XX:XX"):
            ble._require_address({"address": DEVICE})

    @pytest.mark.parametrize("address", ["00:11:22:33:44:55\n", "00:11:22:33:44:55 ",
                                         "00:11:22:33:44:55:66"])
    def test_a_linux_box_refuses_a_bluetooth_address_with_anything_after_it(self, address):
        with pytest.raises(ValueError, match="XX:XX:XX:XX:XX:XX"):
            ble._require_address({"address": address})


class TestReasons:

    @pytest.mark.parametrize("error, reason", [
        ("BLE is not authorized - check macOS privacy settings", darwin_ble.NOT_ALLOWED),
        ("Bluetooth device is turned off", darwin_ble.OFF_OR_ASKING),
        ("Pairing is not available in Core Bluetooth.", darwin_ble.NO_PAIRING),
    ])
    def test_a_macs_reasons(self, error, reason):
        assert darwin_ble.hint(RuntimeError(error)) == reason

    def test_anything_else_is_reported_as_it_is(self):
        assert darwin_ble.hint(RuntimeError("Device with address X was not found")) is None

    def test_install_puts_the_mac_s_checks_in_both_handlers(self, restored):
        darwin_ble.install()
        assert ble._require_address is darwin_ble.require_address
        assert ble.bluez_unavailable_hint is darwin_ble.hint
        assert blufi.bluez_unavailable_hint is darwin_ble.hint

    def test_a_linux_box_keeps_the_bluez_advice(self):
        error = RuntimeError("org.freedesktop.DBus.Error.ServiceUnknown: org.bluez")
        assert ble.bluez_unavailable_hint(error) == ble.BLUEZ_UNAVAILABLE_MESSAGE


class TestHandleCommand:

    def test_unknown_actions(self):
        for handler in (ble, blufi):
            for data in ({"action": "nope"}, {}, None, ["scan"]):
                body, status = handler.handle_command(data)
                assert status == 400 and body["success"] is False, (handler, data)

    def test_a_result_a_bad_value_and_a_device_error(self, restored):
        ble._ACTIONS["scan"] = lambda params: {"message": "Found 0", "value": {"devices": []}}
        assert ble.handle_command({"action": "scan"}) == (
            {"success": True, "action": "scan", "message": "Found 0",
             "value": {"devices": []}}, 200)
        body, status = ble.handle_command({"action": "info", "params": {"address": "x"}})
        assert status == 400 and "XX:XX" in body["error"]

        def broken(params):
            raise RuntimeError("Bluetooth device is turned off")
        ble._ACTIONS["scan"] = broken
        darwin_ble.install()
        body, status = ble.handle_command({"action": "scan"})
        assert (status, body["error"]) == (502, darwin_ble.OFF_OR_ASKING)


class TestBoxRoutes:

    def _app(self):
        app = Flask("box")
        ble.register_ble_routes(app)
        blufi.register_blufi_routes(app)
        return app.test_client()

    @pytest.mark.parametrize("kind", ["ble", "blufi"])
    def test_a_mac_box_forwards_to_the_agent(self, kind):
        body = {"action": "scan", "params": {"timeout": 2}}
        with mock.patch.dict(os.environ, {"LAGER_HOSTLINK": "1"}), \
                mock.patch.object(ble_proxy, "forward",
                                  return_value=({"success": True, "x": 1}, 200)) as forward, \
                mock.patch.object(ble, "handle_command") as here, \
                mock.patch.object(blufi, "handle_command") as here_blufi:
            resp = self._app().post("/%s/command" % kind, json=body)
        assert (resp.status_code, resp.get_json()) == (200, {"success": True, "x": 1})
        forward.assert_called_once_with(kind, body)
        here.assert_not_called()
        here_blufi.assert_not_called()

    @pytest.mark.parametrize("value", [None, "", "0", "true"])
    def test_a_linux_box_answers_itself(self, no_hostlink, value):
        if value is not None:
            os.environ["LAGER_HOSTLINK"] = value
        with mock.patch.object(ble_proxy, "forward") as forward, \
                mock.patch.object(ble, "handle_command",
                                  return_value=({"success": False, "error": "e"}, 409)):
            resp = self._app().post("/ble/command", json={"action": "scan"})
        assert resp.status_code == 409
        forward.assert_not_called()


class _Resp:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload


class TestForwarder:

    def test_the_agent_s_answer_and_status_pass_through(self):
        with mock.patch("requests.post", return_value=_Resp(409, {"success": False, "error": "busy"})) as post:
            assert ble_proxy.forward("blufi", {"action": "scan"}) == (
                {"success": False, "error": "busy"}, 409)
        assert post.call_args[0][0] == ble_proxy.URLS["blufi"]
        assert post.call_args[1]["json"] == {"action": "scan"}

    def test_an_unreachable_or_silent_agent(self):
        import requests

        with mock.patch("requests.post", side_effect=requests.ConnectionError("refused")):
            body, status = ble_proxy.forward("ble", {})
        assert status == 502 and "host agent" in body["error"]
        for payload in (None, ["x"]):
            with mock.patch("requests.post", return_value=_Resp(200, payload)):
                body, status = ble_proxy.forward("ble", {})
            assert status == 502 and body["success"] is False


class TestAgentRoutes:

    @pytest.fixture
    def agent(self, restored):
        darwin_ble.install()
        endpoint = config.Endpoint(token=config.new_token(), port=1, connect_host="127.0.0.1")
        client = worker.install(ble_rpc.install(Flask("agent")), endpoint).test_client()
        headers = {"Authorization": auth.bearer_header(endpoint.token),
                   protocol.PROTOCOL_HEADER: str(protocol.PROTOCOL_VERSION)}
        return client, headers

    def test_the_routes_need_the_token(self, agent):
        client, headers = agent
        with mock.patch.object(ble, "handle_command") as here:
            for path in (ble_rpc.BLE_PATH, ble_rpc.BLUFI_PATH):
                resp = client.post(path, json={"action": "scan"},
                                   headers={protocol.PROTOCOL_HEADER: headers[protocol.PROTOCOL_HEADER]})
                assert resp.status_code == 401
        here.assert_not_called()

    def test_the_mac_s_checks_answer(self, agent):
        client, headers = agent
        resp = client.post(ble_rpc.BLE_PATH, headers=headers,
                           json={"action": "info", "params": {"address": "00:11:22:33:44:55"}})
        assert resp.status_code == 400
        assert "macOS does not show Bluetooth addresses" in resp.get_json()["error"]
        resp = client.post(ble_rpc.BLUFI_PATH, headers=headers, json={"action": "flash"})
        assert resp.status_code == 400
        resp = client.post(ble_rpc.BLE_PATH, headers=headers, data="not json")
        assert resp.status_code == 400

    def test_each_route_reaches_its_own_handler(self, agent):
        client, headers = agent
        with mock.patch.object(ble, "handle_command", return_value=({"a": 1}, 200)) as one, \
                mock.patch.object(blufi, "handle_command", return_value=({"b": 2}, 200)) as two:
            assert client.post(ble_rpc.BLE_PATH, headers=headers, json={"action": "scan"}).get_json() == {"a": 1}
            assert client.post(ble_rpc.BLUFI_PATH, headers=headers, json={"action": "scan"}).get_json() == {"b": 2}
        one.assert_called_once_with({"action": "scan"})
        two.assert_called_once_with({"action": "scan"})


def test_the_agent_installs_the_box_image_s_bluetooth_packages():
    from cli.deployment import macos_box

    with open(os.path.join(ROOT, "box", "lager", "docker", "box.Dockerfile")) as fh:
        image = dict(re.findall(r"'([A-Za-z0-9_.-]+)==([^']+)'", fh.read()))
    wanted = [requirement for what, requirement in macos_box.OPTIONAL_AGENT_REQUIREMENTS
              if what == "Bluetooth (BLE)"]
    pinned = dict(r.split("==") for r in wanted if "==" in r)
    assert set(pinned) == {"bleak", "flask-socketio", "python-socketio"}
    for name, version in pinned.items():
        assert image[name] == version, name
    assert "cryptography" in wanted
