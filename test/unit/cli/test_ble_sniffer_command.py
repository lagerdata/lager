# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for `lager ble-sniffer` (cli/commands/communication/ble_sniffer.py).

Each test runs the real root group against the in-process ``fake_box`` from
conftest.py. The fake box starts a capture job, reports it done on the first
poll unless a test says otherwise, and ``requests.get`` is wrapped so GET
/download-file returns the capture bytes. That checks the whole start, poll,
download and delete sequence and the exact payload of each request. Polling
does not sleep: the command module's ``time`` is replaced. A "scan" or "rssi"
request starts a job with no file, which a test finishes with ``_scan_job``
or ``_rssi_job``.
"""

from __future__ import annotations

import importlib
import json
import struct
import time
from types import SimpleNamespace

import pytest

BOX_FILE = "/tmp/lager-output/ble-sniffer/sniffer1-20261108T000000Z.pcap"
PCAP = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 272)
CAPTURE_VALUE = {"file": BOX_FILE, "bytes": len(PCAP), "packets": 0, "duration": 2.0,
                 "port": "/dev/ttyACM0", "firmware": "5.0.0", "followed": None,
                 "follow_seen": None, "stopped": False}


DEVICES = [
    {"address": "C0:FF:EE:00:12:34", "address_type": "random", "name": "DUT", "packets": 412,
     "rssi_min": -55, "rssi_mean": -48.2, "rssi_max": -44,
     "channels": [
         {"channel": 37, "packets": 140, "rssi_min": -55, "rssi_mean": -47.9, "rssi_max": -44},
         {"channel": 38, "packets": 136, "rssi_min": -54, "rssi_mean": -48.0, "rssi_max": -45},
         {"channel": 39, "packets": 136, "rssi_min": -55, "rssi_mean": -48.6, "rssi_max": -45}]},
    {"address": "45:83:A7:51:5E:C9", "address_type": "public", "name": None, "packets": 9,
     "rssi_min": -90, "rssi_mean": -84.5, "rssi_max": -79,
     "channels": [
         {"channel": 38, "packets": 9, "rssi_min": -90, "rssi_mean": -84.5, "rssi_max": -79}]},
]
RSSI_VALUE = {"devices": DEVICES, "packets": 421, "duration": 2.0, "port": "/dev/ttyACM0",
              "firmware": "5.0.0", "stopped": False}


def _rssi_job(state: str, result: dict | None = None, error: str | None = None,
              kind: str = "rssi") -> dict:
    return {"success": True, "message": f"RSSI measurement j2 {state}",
            "value": {"job": "j2", "kind": kind, "net": "sniffer1", "state": state,
                      "file": None, "duration": 2.0, "elapsed": 2.0,
                      "packets": (result or {}).get("packets", 0), "result": result,
                      "error": error, "error_kind": "backend" if error else None,
                      "file_saved": False}}


SCANNED = [
    {"address": "C0:FF:EE:00:12:34", "address_type": "random", "name": "DUT", "packets": 41,
     "rssi_mean": -48.2, "pdu_types": ["ADV_IND", "SCAN_RSP"], "connectable": True,
     "scannable": True, "flags": 6, "tx_power": -4, "appearance": 0x03C1,
     "services": ["180F", "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"],
     "service_data": [{"uuid": "FE9F", "data": "0102"}],
     "manufacturer_data": [{"company_id": 0x0059, "data": "aa"}],
     "data": "020106", "scan_response": "0409445554"},
    {"address": "45:83:A7:51:5E:C9", "address_type": "public", "name": None, "packets": 3,
     "rssi_mean": -84.5, "pdu_types": ["ADV_NONCONN_IND"], "connectable": False,
     "scannable": False, "flags": None, "tx_power": None, "appearance": None, "services": [],
     "service_data": [], "manufacturer_data": [], "data": "", "scan_response": None},
]
SCAN_VALUE = {"devices": SCANNED, "packets": 44, "duration": 2.0, "port": "/dev/ttyACM0",
              "firmware": "5.0.0", "stopped": False}


def _scan_job(state: str, result: dict | None = None) -> dict:
    return _rssi_job(state, result, kind="scan")


def _job(state: str, result: dict | None = None, error: str | None = None,
         file_saved: bool = False) -> dict:
    return {"success": True, "message": f"Capture j1 {state}",
            "value": {"job": "j1", "net": "sniffer1", "state": state, "file": BOX_FILE,
                      "duration": 2.0, "elapsed": 2.0, "packets": 0, "result": result,
                      "error": error, "error_kind": "backend" if error else None,
                      "file_saved": file_saved}}


@pytest.fixture
def sniffer_box(fake_box, monkeypatch):
    """``fake_box`` with a sniffer net and a /download-file that serves PCAP."""
    import requests

    fake_box.net("sniffer1", "ble-sniffer")
    downloads = []
    base_get = fake_box.get

    def get(url, params=None, **kwargs):
        if url.endswith("/download-file"):
            downloads.append(params["filename"])
            resp = requests.Response()
            resp.status_code = 200 if params["filename"] == BOX_FILE else 404
            resp._content = PCAP if resp.status_code == 200 else b'{"error": "not found"}'
            return resp
        return base_get(url, params=params, **kwargs)

    monkeypatch.setattr("requests.get", get)

    mod = importlib.import_module("cli.commands.communication.ble_sniffer")
    monkeypatch.setattr(mod, "time", SimpleNamespace(sleep=lambda s: None,
                                                     monotonic=time.monotonic))

    def answer(url, body):
        if body["action"] == "start":
            return _job("running")
        if body["action"] == "rssi":
            return _rssi_job("running")
        if body["action"] == "scan":
            return _scan_job("running")
        if body["action"] == "job":
            return _job("done", CAPTURE_VALUE)
        if body["action"] == "delete":
            return {"success": True, "message": "Deleted",
                    "value": {"file": BOX_FILE, "deleted": True}}
        return {"success": True, "message": "Sniffer on /dev/ttyACM0, idle",
                "value": {"serial": "S", "port": "/dev/ttyACM0", "present": True,
                          "busy": False}}

    fake_box.answer = answer
    fake_box.downloads = downloads
    return fake_box


def _actions(box) -> list[str]:
    return [body["action"] for _, body in box.posts]


def _replace(box, action: str, replies):
    """Answer ``action`` with each of ``replies`` in turn (an exception is raised)."""
    answer = box.answer
    queue = list(replies)

    def replaced(url, body):
        if body["action"] == action and queue:
            reply = queue.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply
        return answer(url, body)

    box.answer = replaced


def test_capture_starts_polls_downloads_and_deletes(lager, sniffer_box, tmp_path):
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2", "-o", "cap.pcap")
    assert result.exit_code == 0, result.output
    start, poll, delete = (body for _, body in sniffer_box.posts)
    assert start == {"netname": "sniffer1", "action": "start", "role": "ble-sniffer",
                     "params": {"duration": 2.0, "follow": None, "address_type": None,
                                "follow_by_name": None, "only_advertising": False,
                                "coded": False, "rssi_cut_off": None}}
    assert poll == {"netname": "sniffer1", "action": "job", "role": "ble-sniffer",
                    "params": {"job": "j1"}}
    assert delete == {"netname": "sniffer1", "action": "delete", "role": "ble-sniffer",
                      "params": {"file": BOX_FILE}}
    assert sniffer_box.downloads == [BOX_FILE]
    assert (tmp_path / "cap.pcap").read_bytes() == PCAP
    assert "Saved cap.pcap" in result.output


def test_capture_polls_until_the_job_ends(lager, sniffer_box):
    _replace(sniffer_box, "job", [_job("running"), _job("running")])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2")
    assert result.exit_code == 0, result.output
    assert _actions(sniffer_box) == ["start", "job", "job", "job", "delete"]


def test_capture_options_are_forwarded(lager, sniffer_box):
    result = lager("ble-sniffer", "sniffer1", "capture", "--duration", "3600",
                   "--follow", "AA:BB:CC:DD:EE:FF", "--public", "--only-advertising",
                   "--coded", "--rssi-cut-off", "-70", "--keep")
    assert result.exit_code == 0, result.output
    params = sniffer_box.posts[0][1]["params"]
    assert params == {"duration": 3600.0, "follow": "AA:BB:CC:DD:EE:FF",
                      "address_type": "public", "follow_by_name": None,
                      "only_advertising": True, "coded": True, "rssi_cut_off": -70}
    # --keep: the box copy stays and its path is printed.
    assert _actions(sniffer_box) == ["start", "job"]
    assert f"Box copy: {BOX_FILE}" in result.output


def test_capture_json(lager, sniffer_box):
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2", "-o", "c.pcap", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data == {"netname": "sniffer1", "job": "j1", "file": "c.pcap", "box_file": None,
                    "bytes": len(PCAP), "packets": 0, "duration": 2.0,
                    "port": "/dev/ttyACM0", "firmware": "5.0.0", "followed": None,
                    "follow_seen": None, "stopped": False, "error": None}


@pytest.mark.parametrize("argv, followed, seen, expected, stream", [
    (["--follow-by-name", "DUT"], "11:22:33:44:55:66", True,
     "Followed 11:22:33:44:55:66", "stdout"),
    (["--follow-by-name", "DUT"], None, False,
     "nothing from 'DUT' was captured; no advertisement with that name", "stderr"),
    (["--follow", "11:22:33:44:55:66"], None, False,
     "address type was not known", "stderr"),
    (["--follow", "11:22:33:44:55:66", "--public"], "11:22:33:44:55:66", False,
     "check the address and --public/--random", "stderr"),
])
def test_follow_result_is_reported(lager, sniffer_box, argv, followed, seen, expected, stream):
    _replace(sniffer_box, "job", [
        _job("done", {**CAPTURE_VALUE, "followed": followed, "follow_seen": seen})])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2", *argv)
    assert result.exit_code == 0, result.output
    assert expected in getattr(result, stream)


def test_ctrl_c_stops_the_box_capture_and_saves_it(lager, sniffer_box, tmp_path):
    _replace(sniffer_box, "job", [KeyboardInterrupt(),
                                  _job("done", {**CAPTURE_VALUE, "stopped": True})])
    _replace(sniffer_box, "stop", [{"success": True, "message": "Stopping",
                                    "value": {"stopped": True, "file": BOX_FILE, "job": "j1"}}])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "60", "-o", "cut.pcap")
    assert result.exit_code == 130, result.output
    assert _actions(sniffer_box) == ["start", "job", "stop", "job", "delete"]
    assert (tmp_path / "cut.pcap").read_bytes() == PCAP
    assert "stopped early" in result.output


def test_second_ctrl_c_gives_up(lager, sniffer_box):
    _replace(sniffer_box, "job", [KeyboardInterrupt(), KeyboardInterrupt()])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "60")
    assert result.exit_code == 130
    assert "'lager ble-sniffer sniffer1 status' shows the file" in result.stderr
    assert _actions(sniffer_box) == ["start", "job", "stop", "job"]


def test_ctrl_c_during_the_stop_request_gives_up(lager, sniffer_box):
    _replace(sniffer_box, "job", [KeyboardInterrupt()])
    _replace(sniffer_box, "stop", [KeyboardInterrupt()])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "60")
    assert result.exit_code == 130
    assert "shows the file on the box" in result.stderr


def test_failed_job_without_a_file(lager, sniffer_box):
    _replace(sniffer_box, "job", [_job("failed", error="Sniffer S stopped answering")])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2")
    assert result.exit_code == 1
    assert "Sniffer S stopped answering" in result.output
    assert sniffer_box.downloads == []


def test_failed_job_with_packets_saves_them_and_fails(lager, sniffer_box, tmp_path):
    _replace(sniffer_box, "job", [_job("failed", error="lost; 5 packets in the file",
                                       file_saved=True)])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2", "-o", "part.pcap")
    assert result.exit_code == 1
    assert (tmp_path / "part.pcap").read_bytes() == PCAP
    assert "lost; 5 packets in the file" in result.output
    assert _actions(sniffer_box) == ["start", "job", "delete"]


@pytest.mark.parametrize("argv, message", [
    (["-d", "0.5"], "between 1 and 86400"),
    (["-d", "86401"], "between 1 and 86400"),
    (["--follow", "AA:BB:CC"], "not an address"),
    (["--follow", "AA:BB:CC:DD:EE:FF\n"], "not an address"),
    (["--follow", "AA:BB:CC:DD:EE:FF", "--follow-by-name", "dut"], "cannot be combined"),
    (["--rssi-cut-off", "-5"], "between -255 and -10"),
    (["--public"], "apply only to --follow"),
    (["--only-advertising"], "needs --follow or --follow-by-name"),
    (["--coded", "--follow-by-name", "dut"], "LE Coded PHY"),
])
def test_bad_options_send_nothing(lager, sniffer_box, argv, message):
    result = lager("ble-sniffer", "sniffer1", "capture", *argv)
    assert result.exit_code == 2
    assert message in result.output
    assert sniffer_box.posts == []


def test_unknown_net_sends_nothing(lager, sniffer_box):
    result = lager("ble-sniffer", "nosuch", "capture", "-d", "2")
    assert result.exit_code != 0
    assert sniffer_box.posts == []


def test_failed_download_keeps_the_box_copy(lager, sniffer_box):
    _replace(sniffer_box, "job", [
        _job("done", {**CAPTURE_VALUE, "file": "/tmp/lager-output/ble-sniffer/gone.pcap"})])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2")
    assert result.exit_code == 1
    assert "Download of /tmp/lager-output/ble-sniffer/gone.pcap failed: HTTP 404" in result.output
    assert _actions(sniffer_box) == ["start", "job"]


def test_status(lager, sniffer_box):
    result = lager("ble-sniffer", "sniffer1", "status")
    assert result.exit_code == 0, result.output
    assert sniffer_box.last == {"netname": "sniffer1", "action": "status",
                                "role": "ble-sniffer", "params": {}}
    assert result.output.strip() == "Sniffer on /dev/ttyACM0, idle"


def test_status_shows_the_last_capture(lager, sniffer_box):
    job = _job("running")["value"]
    _replace(sniffer_box, "status", [{"success": True, "message": "Sniffer on /dev/ttyACM0, "
                                      "busy with a capture", "value": {"busy": True,
                                                                       "job": job}}])
    result = lager("ble-sniffer", "sniffer1", "status")
    assert result.exit_code == 0, result.output
    assert f"Last capture: running, 0 packets in 2 of 2 s, {BOX_FILE}" in result.output


def test_status_marks_a_stopped_capture(lager, sniffer_box):
    job = _job("done", {**CAPTURE_VALUE, "stopped": True})["value"]
    _replace(sniffer_box, "status", [{"success": True, "message": "Sniffer on /dev/ttyACM0, idle",
                                      "value": {"busy": False, "job": job}}])
    result = lager("ble-sniffer", "sniffer1", "status")
    assert result.exit_code == 0, result.output
    assert "Last capture: done (stopped early), 0 packets" in result.output


def test_stop_command(lager, sniffer_box):
    _replace(sniffer_box, "stop", [{"success": True,
                                    "message": "Stopping the capture on sniffer S",
                                    "value": {"stopped": True, "file": BOX_FILE, "job": "j1"}}])
    result = lager("ble-sniffer", "sniffer1", "stop", "--json")
    assert result.exit_code == 0, result.output
    assert sniffer_box.last == {"netname": "sniffer1", "action": "stop",
                                "role": "ble-sniffer", "params": {}}
    assert json.loads(result.output) == {"netname": "sniffer1", "stopped": True,
                                         "file": BOX_FILE, "job": "j1"}


def test_start_waits_longer_than_the_box_does(lager, sniffer_box, monkeypatch):
    # The box waits up to 10 s for the sniffer to record before it answers
    # "start"; a client timeout at or under that abandons a capture that
    # still starts.
    timeouts = {}
    base_post = sniffer_box.post

    def post(url, json=None, **kwargs):
        timeouts.setdefault(json["action"], kwargs.get("timeout"))
        return base_post(url, json=json, **kwargs)

    monkeypatch.setattr("requests.post", post)
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2")
    assert result.exit_code == 0, result.output
    assert timeouts["start"] >= 30
    assert timeouts["job"] == 10


def test_ctrl_c_during_start_stops_the_capture(lager, sniffer_box):
    _replace(sniffer_box, "start", [KeyboardInterrupt()])
    _replace(sniffer_box, "stop", [{"success": True, "message": "Stopping",
                                    "value": {"stopped": True, "file": BOX_FILE, "job": "j1"}}])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "3600")
    assert result.exit_code == 130
    assert _actions(sniffer_box) == ["start", "stop"]
    assert "ends it" not in result.stderr


def test_ctrl_c_during_start_retries_the_stop_then_says_how(lager, sniffer_box):
    # The box may not have registered the capture yet when the first stop
    # lands, so the stop is retried before the command gives up.
    nothing = {"success": True, "message": "No capture",
               "value": {"stopped": False, "file": None, "job": None}}
    _replace(sniffer_box, "start", [KeyboardInterrupt()])
    _replace(sniffer_box, "stop", [nothing, nothing, nothing])
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "3600")
    assert result.exit_code == 130
    assert _actions(sniffer_box) == ["start", "stop", "stop", "stop"]
    assert "'lager ble-sniffer sniffer1 stop' ends it" in result.stderr


def test_ctrl_c_during_the_download_says_where_the_file_is(lager, sniffer_box, monkeypatch):
    base_get = __import__("requests").get

    def get(url, params=None, **kwargs):
        if url.endswith("/download-file"):
            raise KeyboardInterrupt()
        return base_get(url, params=params, **kwargs)

    monkeypatch.setattr("requests.get", get)
    result = lager("ble-sniffer", "sniffer1", "capture", "-d", "2")
    assert result.exit_code == 130
    assert "shows the file on the box" in result.stderr
    assert "delete" not in _actions(sniffer_box)


def test_stop_takes_the_box_lock(lager, sniffer_box, monkeypatch):
    # Stopping ends a capture, so it is locked like capture: a box another
    # user holds refuses it instead of printing a read-only note.
    import cli.box_storage as box_storage

    locked = []
    monkeypatch.delenv("LAGER_AUTO_LOCK_DISABLE", raising=False)
    monkeypatch.setattr(box_storage, "auto_lock_acquire_for_command",
                        lambda ip, label, name, **k: locked.append(name) or (lambda: None))
    result = lager("ble-sniffer", "sniffer1", "stop")
    assert result.exit_code == 0, result.output
    assert locked == ["ble-sniffer"]


def test_rssi_starts_polls_and_prints_the_table(lager, sniffer_box):
    _replace(sniffer_box, "job", [_rssi_job("running"), _rssi_job("done", RSSI_VALUE)])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "2")
    assert result.exit_code == 0, result.output
    start, poll, _ = (body for _, body in sniffer_box.posts)
    assert start == {"netname": "sniffer1", "action": "rssi", "role": "ble-sniffer",
                     "params": {"duration": 2.0, "address": None, "channels": None}}
    assert poll == {"netname": "sniffer1", "action": "job", "role": "ble-sniffer",
                    "params": {"job": "j2"}}
    # Nothing to download or delete: the job has no file.
    assert _actions(sniffer_box) == ["rssi", "job", "job"]
    assert sniffer_box.downloads == []
    assert result.output.splitlines()[1:] == [
        "Address            Type    Name  Packets   Mean  Min  Max   Ch37   Ch38   Ch39",
        "C0:FF:EE:00:12:34  random  DUT       412  -48.2  -55  -44  -47.9  -48.0  -48.6",
        "45:83:A7:51:5E:C9  public  -           9  -84.5  -90  -79      -  -84.5      -",
        "2 device(s), 421 packets in 2 s. RSSI is in dBm.",
    ]


def test_rssi_json(lager, sniffer_box):
    _replace(sniffer_box, "job", [_rssi_job("done", RSSI_VALUE)])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "2", "--address",
                   "C0:FF:EE:00:12:34", "--json")
    assert result.exit_code == 0, result.output
    assert sniffer_box.posts[0][1]["params"] == {"duration": 2.0, "channels": None,
                                                 "address": "C0:FF:EE:00:12:34"}
    assert json.loads(result.output) == {
        "netname": "sniffer1", "job": "j2", "devices": DEVICES, "packets": 421,
        "duration": 2.0, "port": "/dev/ttyACM0", "firmware": "5.0.0", "stopped": False}


def test_rssi_of_an_address_not_heard_warns(lager, sniffer_box):
    _replace(sniffer_box, "job", [
        _rssi_job("done", {**RSSI_VALUE, "devices": [], "packets": 0})])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "2", "--address",
                   "11:22:33:44:55:66")
    assert result.exit_code == 0, result.output
    assert "Warning: nothing from 11:22:33:44:55:66 was heard" in result.stderr
    assert "0 device(s), 0 packets in 2 s" in result.stdout
    assert "Address" not in result.stdout


def test_rssi_name_is_made_printable_and_cut(lager, sniffer_box):
    devices = [{**DEVICES[0], "name": "\x1b[31mred"},
               {**DEVICES[1], "name": "A name longer than the column allows"}]
    _replace(sniffer_box, "job", [_rssi_job("done", {**RSSI_VALUE, "devices": devices})])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "2")
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output and "?[31mred" in result.output
    assert "A name longer than th...  " in result.output


def test_rssi_ctrl_c_stops_the_measurement_and_prints_it(lager, sniffer_box):
    _replace(sniffer_box, "job", [KeyboardInterrupt(),
                                  _rssi_job("done", {**RSSI_VALUE, "stopped": True})])
    _replace(sniffer_box, "stop", [{"success": True, "message": "Stopping",
                                    "value": {"stopped": True, "file": None, "job": "j2"}}])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "60")
    assert result.exit_code == 130, result.output
    assert _actions(sniffer_box) == ["rssi", "job", "stop", "job"]
    assert "Stopping the measurement on the Lager Box" in result.stderr
    assert "2 device(s), 421 packets in 2 s, stopped early." in result.stdout


def test_rssi_second_ctrl_c_exits_without_a_file_hint(lager, sniffer_box):
    _replace(sniffer_box, "job", [KeyboardInterrupt(), KeyboardInterrupt()])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "60")
    assert result.exit_code == 130
    assert "file" not in result.stderr
    assert _actions(sniffer_box) == ["rssi", "job", "stop", "job"]


def test_rssi_ctrl_c_during_start_stops_the_measurement(lager, sniffer_box):
    nothing = {"success": True, "message": "Nothing to stop",
               "value": {"stopped": False, "file": None, "job": None}}
    _replace(sniffer_box, "rssi", [KeyboardInterrupt()])
    _replace(sniffer_box, "stop", [nothing, nothing, nothing])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "3600")
    assert result.exit_code == 130
    assert _actions(sniffer_box) == ["rssi", "stop", "stop", "stop"]
    assert "If a measurement started, 'lager ble-sniffer sniffer1 stop' ends it" in result.stderr


def test_rssi_failed_job(lager, sniffer_box):
    _replace(sniffer_box, "job", [
        _rssi_job("failed", error="Sniffer S stopped answering during the RSSI measurement")])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "2", "--json")
    assert result.exit_code == 1
    assert "stopped answering during the RSSI measurement" in result.output
    assert "devices" not in result.output


@pytest.mark.parametrize("argv, message", [
    (["-d", "0.5"], "between 1 and 86400"),
    (["--address", "AA:BB:CC"], "not an address"),
])
def test_rssi_bad_options_send_nothing(lager, sniffer_box, argv, message):
    result = lager("ble-sniffer", "sniffer1", "rssi", *argv)
    assert result.exit_code == 2
    assert message in result.output
    assert sniffer_box.posts == []


def test_rssi_takes_the_box_lock(lager, sniffer_box, monkeypatch):
    import cli.box_storage as box_storage

    locked = []
    monkeypatch.delenv("LAGER_AUTO_LOCK_DISABLE", raising=False)
    monkeypatch.setattr(box_storage, "auto_lock_acquire_for_command",
                        lambda ip, label, name, **k: locked.append(name) or (lambda: None))
    _replace(sniffer_box, "job", [_rssi_job("done", RSSI_VALUE)])
    result = lager("ble-sniffer", "sniffer1", "rssi", "-d", "2")
    assert result.exit_code == 0, result.output
    assert locked == ["ble-sniffer"]


def test_status_shows_the_last_rssi_measurement(lager, sniffer_box):
    job = _rssi_job("done", {**RSSI_VALUE, "stopped": True})["value"]
    _replace(sniffer_box, "status", [{"success": True, "message": "Sniffer on /dev/ttyACM0, idle",
                                      "value": {"busy": False, "job": job}}])
    result = lager("ble-sniffer", "sniffer1", "status")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[1] == (
        "Last RSSI measurement: done (stopped early), 421 packets in 2 of 2 s")


def test_scan_prints_what_each_device_advertised(lager, sniffer_box):
    _replace(sniffer_box, "job", [_scan_job("done", SCAN_VALUE)])
    result = lager("ble-sniffer", "sniffer1", "scan")
    assert result.exit_code == 0, result.output
    # Five seconds unless --duration says otherwise.
    assert sniffer_box.posts[0][1] == {"netname": "sniffer1", "action": "scan",
                                       "role": "ble-sniffer",
                                       "params": {"duration": 5.0, "address": None,
                                                  "channels": None}}
    assert _actions(sniffer_box) == ["scan", "job"]
    assert sniffer_box.downloads == []
    assert result.output.splitlines() == [
        "Scanning on 'sniffer1' for 5 s (Ctrl+C stops early)...",
        "Address            Type    Name  RSSI  Advertising",
        "C0:FF:EE:00:12:34  random  DUT    -48  ADV_IND+SCAN_RSP flags=0x06 tx=-4 "
        "appearance=0x03C1 services=180F,6E400001-B5A3-F393-E0A9-E50E24DCCA9E "
        "service-data=FE9F manufacturer=0x0059",
        "45:83:A7:51:5E:C9  public  -      -84  ADV_NONCONN_IND",
        "2 device(s), 44 packets in 2 s. RSSI is the mean in dBm.",
    ]


def test_scan_json(lager, sniffer_box):
    _replace(sniffer_box, "job", [_scan_job("done", SCAN_VALUE)])
    result = lager("ble-sniffer", "sniffer1", "scan", "-d", "2", "--address",
                   "C0:FF:EE:00:12:34", "--json")
    assert result.exit_code == 0, result.output
    assert sniffer_box.posts[0][1]["params"] == {"duration": 2.0, "channels": None,
                                                 "address": "C0:FF:EE:00:12:34"}
    assert json.loads(result.output) == {
        "netname": "sniffer1", "job": "j2", "devices": SCANNED, "packets": 44,
        "duration": 2.0, "port": "/dev/ttyACM0", "firmware": "5.0.0", "stopped": False}


def test_scan_ctrl_c_stops_the_scan_and_prints_it(lager, sniffer_box):
    _replace(sniffer_box, "job", [KeyboardInterrupt(),
                                  _scan_job("done", {**SCAN_VALUE, "stopped": True})])
    result = lager("ble-sniffer", "sniffer1", "scan", "-d", "60")
    assert result.exit_code == 130, result.output
    assert _actions(sniffer_box) == ["scan", "job", "stop", "job"]
    assert "Stopping the scan on the Lager Box" in result.stderr
    assert "2 device(s), 44 packets in 2 s, stopped early." in result.stdout


def test_scan_of_an_address_not_heard_and_a_bad_one(lager, sniffer_box):
    _replace(sniffer_box, "job", [
        _scan_job("done", {**SCAN_VALUE, "devices": [], "packets": 0})])
    result = lager("ble-sniffer", "sniffer1", "scan", "--address", "11:22:33:44:55:66")
    assert result.exit_code == 0, result.output
    assert "Warning: nothing from 11:22:33:44:55:66 was heard" in result.stderr
    result = lager("ble-sniffer", "sniffer1", "scan", "--address", "AA:BB")
    assert result.exit_code == 2 and "not an address" in result.output


def test_status_shows_the_last_scan(lager, sniffer_box):
    job = _scan_job("done", SCAN_VALUE)["value"]
    _replace(sniffer_box, "status", [{"success": True, "message": "Sniffer on /dev/ttyACM0, idle",
                                      "value": {"busy": False, "job": job}}])
    result = lager("ble-sniffer", "sniffer1", "status")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[1] == "Last scan: done, 44 packets in 2 of 2 s"


@pytest.mark.parametrize("command, argv, channels, line", [
    ("rssi", ["--channel", "38"], [38],
     "Measuring RSSI on 'sniffer1' for 2 s on channel 38 (Ctrl+C stops early)..."),
    ("scan", ["--channel", "39", "--channel", "37"], [39, 37],
     "Scanning on 'sniffer1' for 2 s on channels 39, 37 (Ctrl+C stops early)..."),
])
def test_channel_option_is_sent_and_named(lager, sniffer_box, command, argv, channels, line):
    done = _rssi_job("done", RSSI_VALUE) if command == "rssi" else _scan_job("done", SCAN_VALUE)
    _replace(sniffer_box, "job", [done])
    result = lager("ble-sniffer", "sniffer1", command, "-d", "2", *argv)
    assert result.exit_code == 0, result.output
    assert sniffer_box.posts[0][1]["params"] == {"duration": 2.0, "address": None,
                                                 "channels": channels}
    assert result.output.splitlines()[0] == line


@pytest.mark.parametrize("command", ["scan", "rssi"])
@pytest.mark.parametrize("argv, message", [
    (["--channel", "36"], "36 is not in the range 37<=x<=39"),
    (["--channel", "37", "--channel", "37"], "give each channel once"),
])
def test_bad_channels_send_nothing(lager, sniffer_box, command, argv, message):
    result = lager("ble-sniffer", "sniffer1", command, *argv)
    assert result.exit_code == 2
    assert message in result.output
    assert sniffer_box.posts == []
