# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Webcams on a Box whose cameras are on a macOS host.

The host agent runs each webcam net's stream; the container's webcam calls,
the command route's and a script's net object go to it. Covered: reading
AVFoundation's camera IDs (a UVC camera's location, vendor and product; the
built-in camera's plain ID) and the port path a Linux Box records for the
same USB port; finding a net's camera by an avfoundation, usb-port or USB
VISA address, refusing an address that names no camera or several, and a
saved /dev/videoN, with the cameras that are here named; the agent's route
(behind the link token, only the service's calls, only for a saved webcam
net, a host name and labels a stream can carry, a failure passed back);
what the agent's install changes (listen where the agent listens, its own
Python, AVFoundation devices, the lookups) and a Linux Box's values as
written in the source; the generated stream script on each; the container's
stand-ins and the LAGER_HOSTLINK switch in the webcam package, the command
route (no container-side lookup, the snapshot fetched from the host) and
Net.get. No camera, OpenCV or AVFoundation is involved.
"""
from __future__ import annotations

import ast
import importlib
import json
import os
from pathlib import Path
import sys
import types
from unittest import mock

import pytest
from flask import Flask

from lager.automation.webcam import controls, service, webcam_net_wrapper
from lager.devices import video_id
from lager.host import darwin_camera, darwin_webcam, webcam_rpc, worker
from lager.hostlink import auth, config, protocol, webcam_proxy

BOX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "box")
BUILT_IN = {"unique_id": "3642F2CD-E322-42E7-9360-19815B003AA6",
            "name": "FaceTime HD Camera", "model": "FaceTime HD Camera"}
LOGITECH = {"unique_id": "0x14100000046d0825", "name": "C270 HD WEBCAM",
            "model": "UVC Camera VendorID_1133 ProductID_2085"}
LOGITECH_2 = {"unique_id": "0x14200000046d0825", "name": "C270 HD WEBCAM",
              "model": "UVC Camera VendorID_1133 ProductID_2085"}


def _list(*devices):
    return lambda: [dict(d) for d in devices]


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    """A WebcamService made here keeps its state in a temp folder, never the
    Box's /etc/lager, which a CI runner cannot create."""
    state = service.WebcamStreamState

    def in_tmp(state_file=None, settings_file=None):
        return state(state_file or tmp_path / "webcam_streams.json", settings_file)
    monkeypatch.setattr(service, "WebcamStreamState", in_tmp)


@pytest.fixture
def restored():
    """Everything darwin_webcam.install changes, put back."""
    with mock.patch.dict(service.__dict__), mock.patch.dict(video_id.__dict__), \
            mock.patch.dict(webcam_net_wrapper.__dict__), mock.patch.dict(controls.BACKENDS), \
            mock.patch.object(service.WebcamService, "_is_process_alive",
                              service.WebcamService._is_process_alive):
        yield


# A real Logitech BRIO on location 0x01200000: macOS drops the leading zero.
BRIO = {"unique_id": "0x1200000046d085e", "name": "Logitech BRIO",
        "model": "UVC Camera VendorID_1133 ProductID_2142"}


class _NSString(str):
    def compare_(self, other):  # NSString compare: on ASCII is ordinal
        return (self > other) - (self < other)


class _Device:
    def __init__(self, unique_id, name):
        self._id, self._name = _NSString(unique_id), name

    def uniqueID(self):
        return self._id

    def localizedName(self):
        return self._name

    def modelID(self):
        return ""


class TestOpenCVOrder:

    def test_cameras_are_numbered_as_opencv_numbers_them(self, monkeypatch):
        """OpenCV sorts AVFoundation's video, then muxed, devices by uniqueID
        before it opens index N. The system lists the built-in camera first; a
        BRIO's 0x... ID sorts before it, so the BRIO is OpenCV's 0."""
        video = [_Device(BUILT_IN["unique_id"], "FaceTime HD Camera"),
                 _Device(BRIO["unique_id"], "Logitech BRIO")]
        muxed = [_Device("0000-MUXED", "Muxed")]
        fake = mock.MagicMock(AVMediaTypeVideo="vide", AVMediaTypeMuxed="muxx")
        fake.AVCaptureDevice.devicesWithMediaType_.side_effect = (
            lambda media: {"vide": video, "muxx": muxed}[media])
        monkeypatch.setitem(sys.modules, "AVFoundation", fake)
        listed = darwin_webcam._list_devices()
        assert [d["name"] for d in listed] == ["Muxed", "Logitech BRIO", "FaceTime HD Camera"]
        assert darwin_webcam.resolve("usb-port:1-2", "/dev/video0",
                                     lambda: listed) == "avfoundation:1"


class TestUniqueIds:

    def test_the_ids_are_in_opencv_index_order(self):
        assert darwin_webcam.unique_ids(_list(BRIO, BUILT_IN)) == [
            BRIO["unique_id"], BUILT_IN["unique_id"]]

    def test_with_the_brio_unplugged_its_index_is_the_built_in_camera(self):
        # Why a stream keeps the ID, not the index, to find its camera again.
        assert darwin_webcam.unique_ids(_list(BRIO, BUILT_IN)).index(BRIO["unique_id"]) == 0
        assert darwin_webcam.unique_ids(_list(BUILT_IN))[0] == BUILT_IN["unique_id"]


class TestCameras:

    def test_a_location_written_without_its_leading_zero(self):
        (brio,) = darwin_webcam.cameras(_list(BRIO))
        assert (brio["location"], brio["vid"], brio["pid"]) == ("01200000", "046d", "085e")
        assert brio["port_path"] == "1-2"

    def test_the_brio_is_found_by_port_and_by_serial(self):
        found = _list(BUILT_IN, BRIO)
        assert darwin_webcam.resolve("usb-port:1-2", "/dev/video0", found) == "avfoundation:1"
        assert darwin_webcam.resolve(
            "USB0::0x046D::0x085E::C25D8A09::INSTR", "/dev/video0", found,
            usb_location=lambda vid, pid, serial: ["01200000"]) == "avfoundation:1"

    def test_a_usb_camera_carries_its_port_and_identity(self):
        builtin, usb = darwin_webcam.cameras(_list(BUILT_IN, LOGITECH))
        assert (builtin["index"], builtin["vid"], builtin["port_path"]) == (0, None, None)
        assert (usb["index"], usb["vid"], usb["pid"]) == (1, "046d", "0825")
        assert usb["location"] == "14100000"
        assert usb["port_path"] == "20-1"  # bus 0x14, port 1: the Linux name

    def test_the_model_names_the_ids_when_the_unique_id_does_not(self):
        camera = darwin_webcam.cameras(_list(dict(LOGITECH, unique_id="something-else")))[0]
        assert (camera["vid"], camera["pid"], camera["port_path"]) == ("046d", "0825", None)


class TestResolve:

    def resolve(self, address, devices=(BUILT_IN, LOGITECH), saved="/dev/video0",
                locations=()):
        return darwin_webcam.resolve(address, saved, list_devices=_list(*devices),
                                     usb_location=lambda vid, pid, serial: list(locations))

    def test_by_avfoundation_id(self):
        assert self.resolve("avfoundation:" + BUILT_IN["unique_id"]) == "avfoundation:0"
        assert self.resolve("avfoundation:" + LOGITECH["unique_id"]) == "avfoundation:1"

    def test_by_the_usb_port_a_linux_box_recorded(self):
        assert self.resolve("usb-port:20-1") == "avfoundation:1"

    def test_by_vid_pid_and_serial_through_the_usb_bus(self):
        address = "USB0::0x046D::0x0825::ABC123::INSTR"
        assert self.resolve(address, (BUILT_IN, LOGITECH, LOGITECH_2),
                            locations=["14200000"]) == "avfoundation:2"

    def test_by_vid_and_pid_when_only_one_camera_has_them(self):
        assert self.resolve("USB0::0x046d::0x0825::::INSTR") == "avfoundation:1"

    def test_two_cameras_of_one_model_need_an_id(self):
        with pytest.raises(video_id.VideoDeviceNotFound, match="2 cameras match") as caught:
            self.resolve("USB0::0x046d::0x0825::::INSTR", (LOGITECH, LOGITECH_2))
        assert "avfoundation:0x14200000046d0825" in str(caught.value)

    @pytest.mark.parametrize("address", [
        "avfoundation:not-here", "usb-port:3-4", "USB0::0x046d::0x0825::ABC123::INSTR"])
    def test_a_camera_that_is_not_here_names_those_that_are(self, address):
        with pytest.raises(video_id.VideoDeviceNotFound) as caught:
            self.resolve(address)
        assert "FaceTime HD Camera (avfoundation:%s)" % BUILT_IN["unique_id"] in str(caught.value)

    @pytest.mark.parametrize("address", [None, "", "something"])
    def test_a_saved_device_node_is_not_a_camera_on_a_mac(self, address):
        with pytest.raises(video_id.VideoDeviceNotFound, match="/dev/video0"):
            self.resolve(address)

    def test_no_cameras(self):
        with pytest.raises(video_id.VideoDeviceNotFound, match="no camera"):
            self.resolve("usb-port:1-1", ())


class TestInstall:

    def test_local_box(self, restored):
        darwin_webcam.install(bind="127.0.0.1")
        assert service.STREAM_BIND == "127.0.0.1"
        assert service.STREAM_PYTHON == sys.executable
        assert video_id.resolve_video_device is darwin_webcam.resolve
        assert webcam_net_wrapper.resolve_video_device is darwin_webcam.resolve
        assert service.device_exists("avfoundation:0")
        assert not service.device_exists("avfoundation:x")

    def test_box_reached_from_elsewhere(self, restored):
        darwin_webcam.install(bind="0.0.0.0")
        assert service.STREAM_BIND == "0.0.0.0"

    def test_a_stream_is_told_from_another_process_by_ps(self, restored):
        darwin_webcam.install()
        alive = service.WebcamService()._is_process_alive
        with mock.patch("subprocess.run") as run:
            run.return_value.stdout = "/x/python /tmp/webcam_stream_8086.py\n"
            assert alive(os.getpid(), 8086)
            assert not alive(os.getpid(), 8087)

    def test_linux_values_as_written_in_the_source(self):
        with open(os.path.join(BOX, "lager", "automation", "webcam", "service.py")) as fh:
            tree = ast.parse(fh.read())
        values = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, ast.Assign) and len(node.targets) == 1
                  and isinstance(node.targets[0], ast.Name)
                  and isinstance(node.value, ast.Constant)}
        assert (values["STREAM_BIND"], values["STREAM_PYTHON"]) == ("0.0.0.0", "python3")


class TestStreamScript:

    def _script(self, tmp_path, monkeypatch, device):
        written = {}
        monkeypatch.setattr(service, "subprocess", types.SimpleNamespace(
            run=lambda cmd, **kw: (written.update(cmd=cmd),
                                   types.SimpleNamespace(returncode=0, stdout="4242\n"))[1]))
        state = service.WebcamStreamState(tmp_path / "streams.json")
        svc = service.WebcamService.__new__(service.WebcamService)
        svc.state = state
        real_open = open
        monkeypatch.setattr("builtins.open", lambda path, *a, **k: real_open(
            tmp_path / os.path.basename(path), *a, **k) if str(path).startswith("/tmp/webcam")
            else real_open(path, *a, **k))
        monkeypatch.setattr(service.os, "chmod", lambda *a: None)
        assert svc._start_streaming_process(device, 8086, "cam1", "localhost") == 4242
        return (tmp_path / "webcam_stream_8086.py").read_text(), written["cmd"]

    def test_linux(self, tmp_path, monkeypatch):
        script, cmd = self._script(tmp_path, monkeypatch, "/dev/video0")
        assert 'ThreadedHTTPServer(("0.0.0.0", 8086)' in script
        assert 'VIDEO_DEVICE = "/dev/video0"' in script
        assert cmd.startswith("nohup python3 /tmp/webcam_stream_8086.py ")

    def test_mac(self, tmp_path, monkeypatch, restored):
        monkeypatch.setattr(service, "STREAM_BIND", "127.0.0.1")
        monkeypatch.setattr(service, "STREAM_PYTHON", "/Users/me/Application Support/py")
        script, cmd = self._script(tmp_path, monkeypatch, "avfoundation:1")
        assert 'ThreadedHTTPServer(("127.0.0.1", 8086)' in script
        assert "cv2.CAP_AVFOUNDATION" in script
        # The camera is found again by its unique ID, from this module's file.
        assert str(Path(darwin_webcam.__file__).resolve()) in script
        # The main thread runs a Cocoa run loop and the server runs beside it:
        # without the run loop macOS never updates the process's camera list.
        assert "NSRunLoop" in script
        assert "threading.Thread(target=server.serve_forever, daemon=True).start()" in script
        assert cmd.startswith("nohup '/Users/me/Application Support/py' ")
        compile(script, "webcam_stream_8086.py", "exec")


NETS = [{"name": "cam1", "role": "webcam", "pin": "video0",
         "address": "avfoundation:" + BUILT_IN["unique_id"]},
        {"name": "nopin", "role": "webcam", "address": "usb-port:1-1"},
        {"name": "supply1", "role": "power-supply", "pin": "video0"}]


class TestRoute:

    @pytest.fixture
    def agent(self, monkeypatch):
        from lager.nets.net import Net

        monkeypatch.setattr(Net, "get_local_nets", classmethod(lambda cls: NETS))
        endpoint = config.Endpoint(token=config.new_token(), port=1, connect_host="127.0.0.1")
        client = worker.install(webcam_rpc.install(Flask("agent")), endpoint).test_client()
        headers = {"Authorization": auth.bearer_header(endpoint.token),
                   protocol.PROTOCOL_HEADER: str(protocol.PROTOCOL_VERSION)}

        def call(method, headers=headers, **kwargs):
            resp = client.post(webcam_rpc.CALL_PATH, json={"method": method, "kwargs": kwargs},
                               headers=headers)
            return resp.status_code, resp.get_json()
        return call

    def test_the_route_needs_the_token(self, agent):
        with mock.patch.object(service, "stop_stream") as stop:
            status, _ = agent("stop", headers={}, net_name="cam1")
        assert status == 401
        stop.assert_not_called()

    def test_start_finds_the_camera_from_the_saved_net(self, agent):
        with mock.patch.object(video_id, "resolve_video_device",
                               return_value="avfoundation:0") as resolve, \
                mock.patch.object(service, "start_stream",
                                  return_value={"port": 8086}) as start:
            status, body = agent("start", net_name="cam1", box_ip="localhost",
                                 source="cli", started_by="alice")
        assert (status, body) == (200, {"result": {"port": 8086}})
        resolve.assert_called_once_with(NETS[0]["address"], "/dev/video0")
        start.assert_called_once_with("cam1", "avfoundation:0", "localhost",
                                      source="cli", started_by="alice")

    @pytest.mark.parametrize("method, kwargs", [
        ("start", {"net_name": "not-saved", "box_ip": "localhost"}),
        ("start", {"net_name": "supply1", "box_ip": "localhost"}),   # not a webcam
        ("start", {"net_name": "nopin", "box_ip": "localhost"}),
        ("start", {"net_name": "cam1", "box_ip": 'x"; import os #'}),
        ("start", {"net_name": "cam1", "box_ip": "localhost", "source": "a\nb"}),
        ("start", {"net_name": "cam1", "box_ip": "localhost", "extra": 1}),
        ("stop", {"net_name": ["cam1"]}),
        ("info", {"net_name": "cam1", "box_ip": ""}),
        ("rename", {"old_name": 5, "new_name": "cam1"}),
        ("rename", {"old_name": "old", "new_name": "not-saved"}),
        ("__init__", {}), ("_start", {}), ("stream_host", {}),
    ])
    def test_refused_before_the_service_is_reached(self, agent, method, kwargs):
        with mock.patch.object(service, "start_stream") as start, \
                mock.patch.object(service, "stop_stream") as stop, \
                mock.patch.object(service, "rename_stream") as rename, \
                mock.patch.object(service, "get_stream_info") as info:
            status, body = agent(method, **kwargs)
        assert status == 400, body
        for called in (start, stop, rename, info):
            called.assert_not_called()

    def test_the_other_calls(self, agent):
        with mock.patch.object(service, "stop_stream", return_value=True) as stop, \
                mock.patch.object(service, "get_stream_info", return_value={"port": 8086}), \
                mock.patch.object(service, "get_active_streams", return_value=["cam1"]), \
                mock.patch.object(service, "rename_stream", return_value=True) as rename:
            assert agent("stop", net_name="cam1")[1] == {"result": True}
            assert agent("info", net_name="cam1", box_ip="10.0.0.5")[1] == {"result": {"port": 8086}}
            assert agent("active")[1] == {"result": ["cam1"]}
            assert agent("rename", old_name="old", new_name="cam1")[1] == {"result": True}
        stop.assert_called_once_with("cam1")
        rename.assert_called_once_with("old", "cam1")

    def test_a_failure_is_passed_back(self, agent):
        with mock.patch.object(video_id, "resolve_video_device",
                               side_effect=video_id.VideoDeviceNotFound("No camera matches x")):
            status, body = agent("start", net_name="cam1", box_ip="localhost")
        assert status == 500
        assert body == {"error": "No camera matches x", "type": "VideoDeviceNotFound"}

    def test_wrong_arguments_are_named_without_the_exception(self, agent):
        status, body = agent("active", extra=1)
        assert status == 400
        assert body["error"] == "Wrong arguments for webcam active."

    def test_any_other_failure_keeps_its_detail_in_the_agent_s_log(self, agent):
        with mock.patch.object(service, "get_active_streams",
                               side_effect=OSError("/private/secret/path: denied")):
            status, body = agent("active")
        assert status == 500
        assert body == {"error": webcam_rpc.UNEXPECTED, "type": "RuntimeError"}


class _Resp:
    def __init__(self, status, payload):
        self.status_code, self._payload, self.ok, self.text = status, payload, status < 400, ""

    def json(self):
        return self._payload


class TestContainer:

    def test_the_package_hands_every_call_to_the_agent_under_hostlink(self):
        import lager.automation.webcam as package

        try:
            with mock.patch.dict(os.environ, {"LAGER_HOSTLINK": "1"}):
                importlib.reload(package)
                for name in ("start_stream", "stop_stream", "get_stream_info",
                             "get_active_streams", "rename_stream", "stream_host"):
                    assert getattr(package, name) is getattr(webcam_proxy, name), name
            for value in (None, "", "0", "true"):
                env = {k: v for k, v in os.environ.items() if k != "LAGER_HOSTLINK"}
                if value is not None:
                    env["LAGER_HOSTLINK"] = value
                with mock.patch.dict(os.environ, env, clear=True):
                    importlib.reload(package)
                    assert package.start_stream is service.start_stream, value
        finally:
            importlib.reload(package)

    def test_calls_and_answers(self):
        posts = []

        def post(url, json=None, timeout=None):
            posts.append((url, json))
            return _Resp(200, {"result": {"port": 8086, "url": "http://localhost:8086/"}})

        with mock.patch("requests.post", post):
            webcam_proxy.start_stream("cam1", "/dev/video0", "localhost", source="cli")
        assert posts == [(webcam_proxy.CALL_URL, {"method": "start", "kwargs": {
            "net_name": "cam1", "box_ip": "localhost", "source": "cli", "started_by": None}})]

    def test_errors(self):
        import requests

        with mock.patch("requests.post", return_value=_Resp(
                500, {"error": "No camera matches usb-port:1-1"})), \
                pytest.raises(RuntimeError, match="No camera matches"):
            webcam_proxy.start_stream("cam1", None, "localhost")
        with mock.patch("requests.post", side_effect=requests.ConnectionError("refused")), \
                pytest.raises(RuntimeError, match="host agent"):
            webcam_proxy.stop_stream("cam1")
        with mock.patch("requests.post", return_value=_Resp(400, ["x"])), \
                pytest.raises(RuntimeError, match="refused"):
            webcam_proxy.get_active_streams()

    def test_a_stream_is_reached_on_the_host(self):
        with mock.patch("lager.hostlink.tcp_forward.target_host",
                        return_value="host.docker.internal"):
            assert webcam_proxy.stream_host() == "host.docker.internal"
        assert service.stream_host() == "127.0.0.1"

    def test_net_get_hands_a_script_s_webcam_to_the_agent(self, monkeypatch):
        from lager.hostlink import net_proxy
        from lager.nets.constants import NetType
        from lager.nets.net import Net

        monkeypatch.setattr(Net, "get_local_nets", classmethod(lambda cls: NETS))
        with mock.patch.dict(os.environ, {"LAGER_HOSTLINK": "1"}), \
                mock.patch.object(net_proxy, "open_net", return_value="stand-in") as opened:
            assert Net.get("cam1", type=NetType.Webcam) == "stand-in"
        opened.assert_called_once_with("cam1", "webcam")
        env = {k: v for k, v in os.environ.items() if k != "LAGER_HOSTLINK"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(net_proxy, "open_net") as opened:
            assert isinstance(Net.get("cam1", type=NetType.Webcam),
                              webcam_net_wrapper.WebcamNetWrapper)
        opened.assert_not_called()


class TestCommandRoute:
    """The Box's command route, as the CLI and web UI reach it."""

    def _post(self, body, fake, hostlink):
        import lager.automation as automation_pkg
        from lager.http_handlers import net_command

        app = Flask("box")
        net_command.register_net_command_routes(app)
        env = {k: v for k, v in os.environ.items() if k != "LAGER_HOSTLINK"}
        if hostlink:
            env["LAGER_HOSTLINK"] = "1"
        with mock.patch.dict(sys.modules, {"lager.automation.webcam": fake}), \
                mock.patch.object(automation_pkg, "webcam", fake, create=True), \
                mock.patch.object(net_command, "Net") as net, \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(video_id, "resolve_video_device",
                                  return_value="/dev/video3") as resolve:
            net.get_local_nets.return_value = NETS
            resp = app.test_client().post("/net/command", json=body)
        return resp, resolve

    def _fake(self, **attrs):
        fake = types.ModuleType("lager.automation.webcam")
        fake.stream_host = lambda: "host.docker.internal"
        for name, value in attrs.items():
            setattr(fake, name, value)
        return fake

    def test_start_on_a_mac_leaves_finding_the_camera_to_the_agent(self):
        fake = self._fake(start_stream=mock.Mock(return_value={"url": "u", "port": 8086}))
        resp, resolve = self._post({"netname": "cam1", "action": "start"}, fake, hostlink=True)
        assert resp.status_code == 200, resp.get_json()
        resolve.assert_not_called()
        fake.start_stream.assert_called_once_with(
            "cam1", "/dev/video0", "localhost", source="cli", started_by=None)

    def test_start_on_linux_finds_it_here(self):
        fake = self._fake(start_stream=mock.Mock(return_value={"url": "u", "port": 8086}))
        resp, resolve = self._post({"netname": "cam1", "action": "start"}, fake, hostlink=False)
        assert resp.status_code == 200
        resolve.assert_called_once()
        assert fake.start_stream.call_args[0][1] == "/dev/video3"

    def test_snapshot_is_fetched_where_the_stream_is(self):
        fake = self._fake(get_stream_info=mock.Mock(return_value={"port": 8086, "url": "u"}))
        with mock.patch("requests.get", return_value=mock.Mock(
                status_code=200, content=b"\xff\xd8x")) as get:
            resp, _ = self._post({"netname": "cam1", "action": "snapshot"}, fake, hostlink=True)
        assert resp.status_code == 200
        get.assert_called_once_with("http://host.docker.internal:8086/snapshot/cam1", timeout=8)


# ---------- a Mac camera's modes, name and controls (darwin_camera) ----------

class _FakeCmio:
    """CoreMediaIO as the BRIO answered it on a Mac (2026-12-10), in memory.

    Each control is [native value, (min, max), auto or None]. The BRIO's
    white balance ("temp") has no range and ignores what is written to it.
    """

    def __init__(self):
        self.objects = {
            "brit": [128.0, (0.0, 255.0), None], "ctst": [128.0, (0.0, 255.0), None],
            "satu": [128.0, (0.0, 255.0), None], "shrp": [128.0, (0.0, 255.0), None],
            "gain": [0.0, (0.0, 255.0), True], "bklt": [1.0, (0.0, 1.0), None],
            "xpsr": [156.0, (3.0, 2047.0), True], "fcus": [10.0, (0.0, 255.0), True],
            "temp": [1.0, (0.0, 0.0), False], "pwfq": [2.0, (0.0, 0.0), None],
            "zoom": [200.0, (100.0, 500.0), None],
        }
        self.writes = []

    def controls(self, unique_id):
        return {cls: cls for cls in self.objects} if unique_id == BRIO["unique_id"] else {}

    def value(self, obj):
        return self.objects[obj][0]

    def value_range(self, obj):
        return self.objects[obj][1]

    def automatic(self, obj):
        return self.objects[obj][2]

    def set_value(self, obj, value):
        self.writes.append((obj, "value", value))
        if obj != "temp":
            self.objects[obj][0] = value
        return True

    def set_automatic(self, obj, on):
        self.writes.append((obj, "auto", on))
        self.objects[obj][2] = on
        return True


def _mac_backend(cmio=None):
    return darwin_camera.Backend(
        lambda: [BRIO["unique_id"], BUILT_IN["unique_id"]], cmio=cmio or _FakeCmio(),
        modes=lambda uid: darwin_camera.modes_from_sizes(
            {(640, 480): {30, 120}, (3840, 2160): {30}, (800, 600): {30, 5}}),
        name=lambda uid: "Logitech BRIO" if uid == BRIO["unique_id"] else "FaceTime HD Camera")


class TestDarwinCamera:

    def test_controls_read_as_v4l2_ctl_names_them(self):
        found = _mac_backend().read_controls("avfoundation:0")
        assert found["brightness"] == {"type": "int", "min": 0, "max": 255, "step": 1,
                                       "value": 128, "inactive": False}
        assert found["exposure_time_absolute"]["value"] == 156
        # Auto on: the values it takes over are inactive, as v4l2-ctl says.
        assert found["exposure_time_absolute"]["inactive"] is True
        assert found["focus_absolute"]["inactive"] is True
        assert found["auto_exposure"]["value"] == darwin_camera.EXPOSURE_AUTO
        assert found["focus_automatic_continuous"]["value"] == 1
        assert found["power_line_frequency"]["value"] == 2
        assert found["power_line_frequency"]["menu"][1] == "50 Hz"
        # No range to set it in: left out rather than offered and ignored.
        assert "white_balance_temperature" not in found

    def test_the_viewer_and_scripts_see_them_through_controls_py(self):
        with mock.patch.dict(controls.BACKENDS, {"avfoundation:": _mac_backend()}):
            described = controls.describe_controls("avfoundation:0")
            assert described["exposure"]["auto"] is True
            assert described["focus"]["min"] == 0 and described["focus"]["max"] == 255
            assert described["power_line_frequency"]["options"][2] == {"value": 2, "label": "60 Hz"}
            assert controls.camera_name("avfoundation:0") == "Logitech BRIO"
            assert controls.camera_name("/dev/video0") is None

    def test_a_manual_exposure_turns_the_auto_off_then_sets_the_value(self):
        cmio = _FakeCmio()
        with mock.patch.dict(controls.BACKENDS, {"avfoundation:": _mac_backend(cmio)}):
            taken = controls.apply_controls("avfoundation:0",
                                            {"exposure_auto": False, "exposure": 312, "focus_auto": True})
        assert taken == {"exposure_auto": True, "focus_auto": True, "exposure": True}
        assert cmio.writes == [("gain", "auto", False), ("xpsr", "auto", False),
                               ("fcus", "auto", True), ("xpsr", "value", 312.0)]

    def test_lock_controls_turns_every_auto_off_and_reads_back(self):
        cmio = _FakeCmio()
        with mock.patch.dict(controls.BACKENDS, {"avfoundation:": _mac_backend(cmio)}):
            parsed = controls.read_controls("avfoundation:0")
            wanted = controls.lock_values(parsed, {"exposure": 312, "brightness": 140})
            controls.apply_controls("avfoundation:0", wanted)
            report, ok = controls.compare(wanted, controls.read_values("avfoundation:0"))
        assert ok, report
        assert cmio.objects["xpsr"][2] is False and cmio.objects["fcus"][2] is False
        assert cmio.objects["xpsr"][0] == 312.0 and cmio.objects["brit"][0] == 140.0

    def test_gain_follows_the_exposure_switch_and_a_value_leaves_its_mode_alone(self):
        cmio = _FakeCmio()
        backend = _mac_backend(cmio)
        assert backend.read_controls("avfoundation:0")["gain"]["inactive"] is True
        assert backend.write_control("avfoundation:0", "gain", 20)
        assert cmio.writes == [("gain", "value", 20.0)]
        backend.write_control("avfoundation:0", "auto_exposure", darwin_camera.EXPOSURE_MANUAL)
        assert cmio.objects["gain"][2] is False and cmio.objects["xpsr"][2] is False
        assert backend.read_controls("avfoundation:0")["gain"]["inactive"] is False
        backend.write_control("avfoundation:0", "auto_exposure", darwin_camera.EXPOSURE_AUTO)
        assert cmio.objects["gain"][2] is True and cmio.objects["xpsr"][2] is True

    def test_a_value_out_of_range_is_clamped_as_on_linux(self):
        cmio = _FakeCmio()
        with mock.patch.dict(controls.BACKENDS, {"avfoundation:": _mac_backend(cmio)}):
            assert controls.set_control("avfoundation:0", "brightness", 999)
        assert cmio.objects["brit"][0] == 255.0

    def test_modes_are_largest_first_and_full_res_keeps_the_aspect(self):
        modes = _mac_backend().list_modes("avfoundation:0")
        assert modes[0] == {"width": 3840, "height": 2160, "fps": [30]}
        assert modes[-1] == {"width": 640, "height": 480, "fps": [120, 30]}
        assert controls.largest_mode(modes, like={"width": 640, "height": 480})["width"] == 800

    def test_a_camera_that_is_not_there_has_nothing(self):
        backend = _mac_backend()
        assert backend.read_controls("avfoundation:1") == {}      # the built-in: no CMIO controls here
        assert backend.read_controls("avfoundation:7") == {}
        assert backend.list_modes("avfoundation:7") == []
        assert backend.name("avfoundation:7") is None
        assert backend.write_control("avfoundation:7", "brightness", 100) is False

    def test_a_stream_pinned_to_its_camera_never_describes_another(self):
        listed = [BRIO["unique_id"], BUILT_IN["unique_id"]]
        backend = darwin_camera.Backend(
            lambda: list(listed), cmio=_FakeCmio(), pinned=BRIO["unique_id"],
            modes=lambda uid: [{"width": 640, "height": 480, "fps": [30]}],
            name=lambda uid: "Logitech BRIO" if uid == BRIO["unique_id"] else "MacBook Pro Camera")
        assert backend.name("avfoundation:0") == "Logitech BRIO"
        listed[:] = [BUILT_IN["unique_id"]]   # unplugged: index 0 is the Mac's own camera
        assert backend.name("avfoundation:0") is None
        assert backend.list_modes("avfoundation:0") == []
        assert backend.read_controls("avfoundation:0") == {}
        assert backend.write_control("avfoundation:0", "brightness", 99) is False
        listed[:] = [BUILT_IN["unique_id"], BRIO["unique_id"]]   # back, at another index
        assert backend.name("avfoundation:0") == "Logitech BRIO"

    def test_install_registers_the_helper_backend_for_mac_cameras(self, restored):
        darwin_webcam.install()
        assert isinstance(controls.BACKENDS.get("avfoundation:"), darwin_camera.HelperBackend)

    def test_the_agent_asks_a_fresh_helper_for_every_read_and_write(self, monkeypatch):
        calls = []
        answers = {"read": json.dumps({"brightness": {"type": "int", "min": 0, "max": 255, "step": 1,
                                                      "value": 120, "inactive": False},
                                       "power_line_frequency": {"type": "menu", "min": 0, "max": 2, "value": 2,
                                                                "inactive": False,
                                                                "menu": {"0": "Disabled", "2": "60 Hz"}}}),
                   "write": "true"}

        def run(cmd, **kwargs):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout=answers[cmd[2]], stderr="")
        monkeypatch.setattr(darwin_camera.subprocess, "run", run)
        backend = darwin_camera.HelperBackend(lambda: [BRIO["unique_id"]])
        found = backend.read_controls("avfoundation:0")
        assert found["brightness"]["value"] == 120
        assert found["power_line_frequency"]["menu"] == {0: "Disabled", 2: "60 Hz"}
        assert backend.write_control("avfoundation:0", "brightness", 140) is True
        assert calls[0][1:] == [darwin_camera.__file__, "read", BRIO["unique_id"]]
        assert calls[1][1:] == [darwin_camera.__file__, "write", BRIO["unique_id"], "brightness", "140"]
        assert backend.write_control("avfoundation:5", "brightness", 140) is False

    def test_a_helper_that_keeps_failing_is_no_controls_and_no_write_and_is_logged(
            self, monkeypatch, caplog):
        calls = []
        monkeypatch.setattr(darwin_camera.subprocess, "run", lambda cmd, **kw: (
            calls.append(cmd), types.SimpleNamespace(returncode=1, stdout="",
                                                     stderr="Traceback\nOSError: boom"))[1])
        monkeypatch.setattr(darwin_camera.time, "sleep", lambda s: None)
        backend = darwin_camera.HelperBackend(lambda: [BRIO["unique_id"]])
        assert backend.read_controls("avfoundation:0") == {}
        assert backend.write_control("avfoundation:0", "brightness", 140) is False
        assert len(calls) == 2 * darwin_camera.HelperBackend.ATTEMPTS
        assert "OSError: boom" in caplog.text

    def test_controls_missing_just_after_a_replug_are_asked_for_again(self, monkeypatch):
        answers = iter(["{}", json.dumps({"brightness": {"type": "int", "min": 0, "max": 255,
                                                         "step": 1, "value": 99, "inactive": False}})])
        monkeypatch.setattr(darwin_camera.subprocess, "run", lambda cmd, **kw: types.SimpleNamespace(
            returncode=0, stdout=next(answers), stderr=""))
        monkeypatch.setattr(darwin_camera.time, "sleep", lambda s: None)
        backend = darwin_camera.HelperBackend(lambda: [BRIO["unique_id"]])
        assert backend.read_controls("avfoundation:0")["brightness"]["value"] == 99

    def test_a_refused_write_is_not_retried(self, monkeypatch):
        calls = []
        monkeypatch.setattr(darwin_camera.subprocess, "run", lambda cmd, **kw: (
            calls.append(cmd), types.SimpleNamespace(returncode=0, stdout="false", stderr=""))[1])
        backend = darwin_camera.HelperBackend(lambda: [BRIO["unique_id"]])
        assert backend.write_control("avfoundation:0", "brightness", 140) is False
        assert len(calls) == 1

    def test_a_linux_device_still_goes_to_v4l2_ctl(self):
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.dict(controls.BACKENDS, {"avfoundation:": _mac_backend()}):
            controls.list_modes("/dev/video0", run=run)
        assert calls and calls[0][0] == "v4l2-ctl"
