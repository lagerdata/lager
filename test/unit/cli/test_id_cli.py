# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager id`: show, new, set and add, against a fake box serving /id."""

from __future__ import annotations

import importlib
import json
import re

import pytest
from click.testing import CliRunner
from unittest.mock import patch

id_mod = importlib.import_module("cli.commands.box.id")
nets_mod = importlib.import_module("cli.commands.box.nets")
from test.unit.cli.nets_http_fake import FakeBoxHTTP, FakeResponse  # noqa: E402

BENCH = "3f9a1c0b77e2"
DUT = "77aa01c3d2e4"


class IdBox(FakeBoxHTTP):
    """Serves /id the way box/lager/http_handlers/id_handler.py does."""

    def __init__(self, routes=True, refuse_writes=False):
        super().__init__([])
        self.routes = routes
        self.refuse_writes = refuse_writes

    def _id_net(self):
        found = [n for n in self.saved_nets if n.get("role") == "id"]
        if not found:
            return None, FakeResponse(404, {"success": False, "code": "no_id_net",
                                            "error": "this Box has no ID net"})
        return found[0], None

    def _answer(self, rec):
        p = rec.get("params") or {}
        return FakeResponse(200, {"success": True, "net": rec["name"],
                                  "source": p.get("source"),
                                  "bench": p.get("bench_uid"), "dut": p.get("dut_uid")})

    def _route(self, method, path, body, params):
        if path == "/id":
            if not self.routes:
                return FakeResponse(404, None)  # an older box: Flask's HTML 404
            rec, err = self._id_net()
            if err:
                return err
            if method == "GET":
                return self._answer(rec)
            if self.refuse_writes:
                return FakeResponse(403, {"success": False, "reason": "policy_denied",
                                          "error": "not in envelope", "net": rec["name"],
                                          "action": "flash"})
            p = dict(rec.get("params") or {})
            for key, field in (("bench", "bench_uid"), ("dut", "dut_uid")):
                if key in body:
                    if body[key] is None:
                        p.pop(field, None)
                    else:
                        p[field] = body[key]
            rec["params"] = p
            return self._answer(rec)
        return super()._route(method, path, body, params)


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # outside any repository: no lager.yaml
    box = IdBox()
    with patch("requests.request", box.request), \
            patch.object(id_mod, "resolve_box_locked", lambda ctx, b, name: b or "b"), \
            patch.object(nets_mod, "_forget_cached_debug_nets", lambda b: None):
        yield box


def _invoke(*args, input=None):
    result = CliRunner().invoke(id_mod.id_, list(args), catch_exceptions=False, input=input)
    try:
        stderr = result.stderr
    except ValueError:
        stderr = ""
    return result, result.output + (stderr if stderr not in result.output else "")


def _virtual(bench=BENCH, dut=DUT):
    params = {"source": "virtual"}
    if bench:
        params["bench_uid"] = bench
    if dut:
        params["dut_uid"] = dut
    return {"name": "id", "role": "id", "instrument": "Virtual_ID", "params": params}


# --- lager id new -----------------------------------------------------------

def test_new_makes_12_hex_character_uids():
    result, out = _invoke("new", "--count", "3")
    assert result.exit_code == 0, out
    uids = out.split()
    assert len(uids) == 3 and len(set(uids)) == 3
    assert all(re.fullmatch(r"[0-9a-f]{12}", u) for u in uids)


def test_new_json():
    result, _ = _invoke("new", "--json")
    assert re.fullmatch(r"[0-9a-f]{12}", json.loads(result.output)["uids"][0])


# --- lager id (show) --------------------------------------------------------

def test_show(fake):
    fake.saved_nets.append(_virtual())
    result, out = _invoke("--box", "b")
    assert result.exit_code == 0, out
    assert f"Bench:    {BENCH}" in out and f"DUT:      {DUT}" in out
    assert "ID net 'id' (virtual)" in out
    assert "No lager.yaml was found" in out


def test_show_unset(fake):
    fake.saved_nets.append(_virtual(bench=None, dut=None))
    result, out = _invoke("--box", "b")
    assert "Bench:    (not set)" in out


def test_show_json(fake):
    fake.saved_nets.append(_virtual())
    result, _ = _invoke("--box", "b", "--json")
    body = json.loads(result.output)
    assert {k: body[k] for k in ("net", "source", "bench", "dut")} == {
        "net": "id", "source": "virtual", "bench": BENCH, "dut": DUT}
    assert body["registry"] is None and body["bench_entry"] is None


def test_show_with_no_id_net_says_how_to_add_one(fake):
    result, out = _invoke("--box", "b")
    assert result.exit_code != 0
    assert "This box has no ID net." in out
    assert "lager id add --source virtual" in out


def test_an_older_box_is_told_to_update(fake):
    fake.routes = False
    result, out = _invoke("--box", "b")
    assert result.exit_code != 0
    assert "does not know about ID nets" in out and "lager update" in out


# --- lager id set -----------------------------------------------------------

def test_set_dut_keeps_the_bench(fake):
    fake.saved_nets.append(_virtual())
    result, out = _invoke("set", "--dut", "0123456789AB", "--box", "b")
    assert result.exit_code == 0, out
    puts = [c for c in fake.calls if c[0] == "PUT" and c[1] == "/id"]
    assert puts[-1][2] == {"dut": "0123456789ab"}
    assert fake.saved_nets[0]["params"]["bench_uid"] == BENCH


def test_set_none_clears(fake):
    fake.saved_nets.append(_virtual())
    _invoke("set", "--bench", "none", "--box", "b")
    assert [c for c in fake.calls if c[0] == "PUT"][-1][2] == {"bench": None}


def test_set_needs_a_uid(fake):
    result, out = _invoke("set", "--box", "b")
    assert result.exit_code == 2
    assert "Give --bench UID, --dut UID or both" in out


@pytest.mark.parametrize("bad", ["abc", "3f9a1c0b77e2ff", "zz9a1c0b77e2"])
def test_set_refuses_a_malformed_uid_before_asking_the_box(fake, bad):
    result, out = _invoke("set", "--dut", bad, "--box", "b")
    assert result.exit_code == 2
    assert "is not a UID" in out
    assert fake.calls == []


def test_set_refused_by_the_policy_exits_with_the_policy_code(fake):
    fake.saved_nets.append(_virtual())
    fake.refuse_writes = True
    result, out = _invoke("set", "--dut", "0123456789ab", "--box", "b")
    assert result.exit_code == 11  # exit_codes.POLICY_DENIED


def test_box_given_to_the_group_reaches_the_subcommand(fake):
    seen = []
    fake.saved_nets.append(_virtual())
    with patch.object(id_mod, "resolve_box_locked",
                      lambda ctx, b, name: seen.append(b) or "b"):
        _invoke("--box", "bench-7", "set", "--dut", "0123456789ab")
    assert seen == ["bench-7"]


# --- lager id add -----------------------------------------------------------

def test_add_a_virtual_id_net_and_its_uids(fake):
    result, out = _invoke("add", "--source", "virtual", "--bench", BENCH,
                          "--dut", DUT, "--box", "b")
    assert result.exit_code == 0, out
    rec = fake.saved_nets[0]
    assert rec["role"] == "id" and rec["instrument"] == "Virtual_ID"
    # The UIDs are written through PUT /id, which checks the policy.
    assert ("PUT", "/id", {"bench": BENCH, "dut": DUT}, {}) in fake.calls
    assert rec["params"] == {"source": "virtual", "bench_uid": BENCH, "dut_uid": DUT}


def test_add_refuses_a_second_id_net(fake):
    fake.saved_nets.append(_virtual())
    result, out = _invoke("add", "--source", "virtual", "--name", "id2", "--box", "b")
    assert result.exit_code != 0
    assert "already has an ID net (id)" in out
    assert len(fake.saved_nets) == 1


def test_add_refuses_a_taken_name(fake):
    fake.saved_nets.append({"name": "id", "role": "gpio", "instrument": "LabJack_T7"})
    result, out = _invoke("add", "--source", "virtual", "--box", "b")
    assert result.exit_code != 0
    assert "A net named 'id' already exists" in out


# --- lager id add --source eeprom ---------------------------------------------

T7 = {"name": "LabJack_T7", "address": "USB0::0x0CD5::0x0007::470012345::INSTR",
      "channels": {"i2c": ["FIO4-FIO5"]}}
FT = {"name": "FTDI_FT4232H", "address": "USB0::0x0403::0x6011::FT1::INSTR",
      "channels": {"i2c": ["I2C"]}}


def test_add_an_eeprom_id_net_on_a_labjack(fake):
    fake.instruments = [T7]
    result, out = _invoke("add", "--source", "eeprom", "--adapter", "labjack_t7",
                          "--sda", "FIO5", "--scl", "FIO4", "--chip-address", "0x51",
                          "--box", "b")
    assert result.exit_code == 0, out
    assert fake.saved_nets[0] == {
        "name": "id", "role": "id", "instrument": "EEPROM_24C02",
        "address": T7["address"],
        "params": {"source": "eeprom", "adapter": "LabJack_T7", "chip_address": 0x51,
                   "sda_pin": 5, "scl_pin": 4}}


def test_add_an_eeprom_id_net_on_an_ftdi_channel(fake):
    fake.instruments = [FT]
    result, out = _invoke("add", "--source", "eeprom", "--adapter", "FTDI_FT4232H",
                          "--interface", "b", "--chip-address", "0x68", "--box", "b")
    assert result.exit_code == 2, out  # an RTC's address, not a 24C02's
    result, out = _invoke("add", "--source", "eeprom", "--adapter", "FTDI_FT4232H",
                          "--interface", "b", "--chip-address", "0x50", "--box", "b")
    assert result.exit_code == 0, out
    assert fake.saved_nets[0]["params"]["interface"] == "B"


@pytest.mark.parametrize("args, says", [
    (["--adapter", "LabJack_T7", "--chip-address", "0x50"], "--sda, --scl"),
    (["--adapter", "LabJack_T7", "--sda", "FIO5", "--scl", "FIO4"], "--chip-address"),
    (["--adapter", "FTDI_FT4232H", "--chip-address", "0x50"], "--interface"),
    (["--adapter", "FTDI_FT4232H", "--interface", "C", "--chip-address", "0x50"],
     "channel A or B"),
    (["--adapter", "Aardvark", "--sda", "FIO5", "--chip-address", "0x50"],
     "do not apply to Aardvark"),
    (["--adapter", "Rigol_DP832", "--chip-address", "0x50"], "cannot reach an ID EEPROM"),
    (["--chip-address", "0x50"], "needs --adapter"),
    (["--adapter", "LabJack_U3", "--sda", "FIO1", "--scl", "FIO4",
      "--chip-address", "0x50"], "Invalid LabJack pin"),
])
def test_eeprom_wiring_is_stated_never_guessed(fake, args, says):
    fake.instruments = [T7, FT]
    result, out = _invoke("add", "--source", "eeprom", *args, "--box", "b")
    assert result.exit_code == 2, out
    assert says in out
    assert fake.saved_nets == []


def test_eeprom_options_are_refused_for_a_virtual_id_net(fake):
    result, out = _invoke("add", "--source", "virtual", "--adapter", "LabJack_T7",
                          "--box", "b")
    assert result.exit_code == 2
    assert "only apply to --source eeprom" in out


def test_an_adapter_that_is_not_connected_or_ambiguous(fake):
    args = ["add", "--source", "eeprom", "--adapter", "LabJack_T7", "--sda", "FIO5",
            "--scl", "FIO4", "--chip-address", "0x50", "--box", "b"]
    result, out = _invoke(*args)
    assert result.exit_code != 0 and "No LabJack_T7 is connected" in out
    fake.instruments = [T7, dict(T7, address="USB0::0x0CD5::0x0007::470099999::INSTR")]
    result, out = _invoke(*args)
    assert result.exit_code != 0 and "--adapter-address" in out
    result, out = _invoke(*args, "--adapter-address", T7["address"])
    assert result.exit_code == 0, out


def test_set_force_is_sent(fake):
    fake.saved_nets.append(_virtual())
    _invoke("set", "--dut", DUT, "--force", "--box", "b")
    assert [c for c in fake.calls if c[0] == "PUT"][-1][2] == {"dut": DUT, "force": True}


def test_a_blank_eeprom_says_how_to_write_one(fake):
    fake.saved_nets.append(_virtual())
    orig = fake._route

    def blank(method, path, body, params):
        if path == "/id" and method == "GET":
            return FakeResponse(409, {"success": False, "code": "blank",
                                      "error": "the EEPROM is blank: no ID has been "
                                               "written to it"})
        return orig(method, path, body, params)
    fake._route = blank
    result, out = _invoke("--box", "b")
    assert result.exit_code != 0
    assert "the EEPROM is blank" in out and "lager id set --bench UID --dut UID" in out


def test_the_eeprom_adapter_table_matches_the_box():
    import ast
    from pathlib import Path
    path = Path(__file__).resolve().parents[3] / "box/lager/nets/id_net.py"
    tree = ast.parse(path.read_text())
    node = next(n.value for n in tree.body if isinstance(n, ast.Assign)
                and any(getattr(t, "id", None) == "EEPROM_ADAPTERS" for t in n.targets))
    assert ast.literal_eval(node) == id_mod.EEPROM_ADAPTERS


# --- lager id add --source usb ------------------------------------------------

def test_add_a_usb_id_net(fake):
    result, out = _invoke("add", "--source", "usb", "--vid-pid", "0x0781:5567",
                          "--serial", "4C530001", "--box", "b")
    assert result.exit_code == 0, out
    assert fake.saved_nets[0] == {
        "name": "id", "role": "id", "instrument": "USB_Stick_ID",
        "address": "usb-stick:0781:5567:4C530001",
        "params": {"source": "usb", "vid": "0781", "pid": "5567", "serial": "4C530001"}}
    assert "lager box-config udev add 0781:5567 --block" in out


@pytest.mark.parametrize("args, says", [
    ([], "needs --vid-pid"),
    (["--vid-pid", "781:5567"], "is not VID:PID"),
    (["--vid-pid", "0781-5567"], "is not VID:PID"),
])
def test_usb_needs_a_vid_pid(fake, args, says):
    result, out = _invoke("add", "--source", "usb", *args, "--box", "b")
    assert result.exit_code == 2 and says in out
    assert fake.saved_nets == []


def test_usb_options_only_apply_to_usb(fake):
    result, out = _invoke("add", "--source", "virtual", "--vid-pid", "0781:5567",
                          "--box", "b")
    assert result.exit_code == 2 and "only apply to --source usb" in out
