# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager nets apply / diff / export` and the bench file they read and write."""

from __future__ import annotations

import ast
import base64
import importlib
import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from unittest.mock import patch

nets_mod = importlib.import_module("cli.commands.box.nets")
bf = importlib.import_module("cli.commands.box.bench_file")
from test.unit.cli.nets_http_fake import FakeBoxHTTP  # noqa: E402

REPO = Path(__file__).resolve().parents[3]


def _device(name, address, channels, **extra):
    return {"name": name, "vid": "0000", "pid": "0000", "serial": "S",
            "address": address, "net_type": list(channels), "channels": channels,
            **extra}


def _bench(serial: str) -> list[dict]:
    """One bench's instruments; *serial* stands for the units on one Box."""
    return [
        _device("Rigol_DP832", f"USB0::0x1AB1::0x0E11::DP{serial}::INSTR",
                {"power-supply": ["1", "2", "3"]}),
        _device("LabJack_T7", f"USB0::0x0CD5::0x0007::47{serial}::INSTR",
                {"gpio": ["FIO4", "FIO5"], "i2c": ["FIO4-FIO5"]}),
        # A real J-Link reports DEVICE_TYPE; the channel is the target chip.
        _device("J-Link", f"USB0::0x1366::0x0101::JL{serial}::INSTR",
                {"debug": ["DEVICE_TYPE"]}),
        _device("Rigol_MSO5204", f"USB0::0x1AB1::0x0515::MS{serial}::INSTR",
                {"scope": []}),
        _device("FTDI_FT232R", f"USB0::0x0403::0x6001::FT{serial}::INSTR",
                {"uart": [f"/dev/ttyUSB-{serial}"]}, tty_paths=[f"/dev/ttyUSB-{serial}"]),
    ]


BENCH_YAML = """\
summary: Motor controller bench
nets:
  - name: vdd
    type: power-supply
    instrument: Rigol_DP832
    channel: 1
    attaches_to: [VDD_3V3]
    safety_limits: {max_voltage: 3.6, max_current: 0.5}
    safe_state: off
  - name: reset
    type: gpio
    instrument: LabJack_T7
    channel: FIO4
    power_up: high
  - name: sensor_bus
    type: i2c
    instrument: LabJack_T7
    params: {sda_pin: EIO0, scl_pin: EIO1, frequency_hz: 400000}
  - name: console
    type: uart
    instrument: FTDI_FT232R
    params: {baudrate: 115200}
  - name: swd
    type: debug
    instrument: J-Link
    channel: STM32F407VG
    script: scripts/swd.JLinkScript
    console: console
  - name: scope
    type: scope
    instrument: Rigol_MSO5204
"""


class Boxes:
    """Several fake Boxes; requests go to the one named by the URL's host."""

    def __init__(self):
        self.by_name: dict[str, FakeBoxHTTP] = {}

    def add(self, name, instruments):
        self.by_name[name] = FakeBoxHTTP(instruments)
        return self.by_name[name]

    def request(self, method, url, **kwargs):
        host = url.split("://", 1)[1].split(":", 1)[0]
        return self.by_name[host].request(method, url, **kwargs)


@pytest.fixture
def boxes():
    b = Boxes()
    with patch("requests.request", b.request), \
            patch.object(nets_mod, "_resolve_box", lambda ctx, name, **kw: name), \
            patch.object(nets_mod, "_forget_cached_debug_nets", lambda box: None):
        yield b


@pytest.fixture
def bench_dir(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "swd.JLinkScript").write_bytes(
        b'void ResetTarget(void) { JLINK_ExecCommand("x"); }\n')
    (tmp_path / "bench.yaml").write_text(BENCH_YAML)
    return tmp_path


def _invoke(*args, input=None):
    result = CliRunner().invoke(nets_mod.nets, list(args), catch_exceptions=False,
                                input=input)
    try:
        stderr = result.stderr
    except ValueError:
        stderr = ""
    return result, result.output + (stderr if stderr not in result.output else "")


def _by_name(box):
    return {n["name"]: n for n in box.saved_nets}


# --------------------------------------------------------------------------- #
# apply                                                                       #
# --------------------------------------------------------------------------- #

def test_apply_creates_every_net_on_an_empty_box(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    nets = _by_name(box)
    assert set(nets) == {"vdd", "reset", "sensor_bus", "console", "swd", "scope"}
    assert nets["swd"]["pin"] == "STM32F407VG"
    assert nets["scope"]["pin"] == ""
    assert nets["vdd"]["address"] == "USB0::0x1AB1::0x0E11::DP1::INSTR"
    assert nets["vdd"]["pin"] == "1"
    assert nets["vdd"]["safety_limits"] == {"max_voltage": 3.6, "max_current": 0.5}
    assert nets["vdd"]["safe_state"] == "off"
    assert nets["vdd"]["attaches_to"] == ["VDD_3V3"]
    assert nets["reset"]["power_up"] == "high"
    assert nets["sensor_bus"]["params"] == {"sda_pin": 8, "scl_pin": 9,
                                            "frequency_hz": 400000}
    assert nets["sensor_bus"]["pin"] == "SDA:EIO0 SCL:EIO1"
    assert nets["console"]["pin"] == "/dev/ttyUSB-1"
    assert nets["console"]["params"] == {"baudrate": 115200}
    assert base64.b64decode(nets["swd"]["jlink_script"]).startswith(b"void ResetTarget")
    assert nets["swd"]["console_net"] == "console"


def test_one_file_fits_two_boxes_with_different_units(boxes, bench_dir):
    a, b = boxes.add("a", _bench("1")), boxes.add("b", _bench("2"))
    for name in ("a", "b"):
        result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", name)
        assert result.exit_code == 0, out
    assert _by_name(a)["vdd"]["address"].endswith("DP1::INSTR")
    assert _by_name(b)["vdd"]["address"].endswith("DP2::INSTR")
    assert _by_name(b)["console"]["pin"] == "/dev/ttyUSB-2"


def test_apply_again_changes_nothing(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    puts = len([c for c in box.calls if c[0] == "PUT"])
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    assert "already match" in out
    assert len([c for c in box.calls if c[0] == "PUT"]) == puts


def test_apply_adds_what_is_missing_when_the_rest_matches(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    box.saved_nets = [n for n in box.saved_nets if n["name"] != "reset"]
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    assert "reset" in _by_name(box)


def test_apply_refuses_a_box_whose_nets_differ(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    _by_name(box)["vdd"]["pin"] = "2"
    box.saved_nets.append({"name": "stray", "role": "gpio", "instrument": "LabJack_T7",
                           "address": "USB0::0x0CD5::0x0007::471::INSTR", "pin": "FIO5"})
    before = json.dumps(box.saved_nets, sort_keys=True)
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 1
    assert "~ vdd" in out and "pin: Box 2, file 1" in out
    assert "- stray" in out
    assert "nothing was changed" in out
    assert json.dumps(box.saved_nets, sort_keys=True) == before


def test_force_replaces_and_deletes_and_keeps_what_the_file_does_not_manage(
        boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    vdd = _by_name(box)["vdd"]
    vdd["pin"] = "2"
    vdd["purpose"] = "kept for the control plane"
    box.saved_nets.append({"name": "stray", "role": "gpio", "instrument": "LabJack_T7",
                           "address": "USB0::0x0CD5::0x0007::471::INSTR", "pin": "FIO5"})
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a",
                          "--force", "--yes")
    assert result.exit_code == 0, out
    nets = _by_name(box)
    assert "stray" not in nets
    assert nets["vdd"]["pin"] == "1"
    assert nets["vdd"]["purpose"] == "kept for the control plane"
    # A re-created power supply net keeps its limits.
    assert nets["vdd"]["safety_limits"] == {"max_voltage": 3.6, "max_current": 0.5}


def test_force_asks_first(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    _by_name(box)["vdd"]["pin"] = "2"
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a",
                          "--force", input="n\n")
    assert result.exit_code == 7  # exit_codes.DECLINED
    assert _by_name(box)["vdd"]["pin"] == "2"


def test_force_goes_through_the_lock_check(bench_dir):
    seen = []

    def resolve(ctx, name, **kw):
        seen.append(kw)
        ctx.exit(6)

    with patch.object(nets_mod, "_resolve_box", resolve):
        result, _ = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a",
                            "--force", "--yes")
    assert result.exit_code == 6
    assert seen == [{}]  # not read_only: a lock held by someone else refuses it


def test_router_and_custom_nets_are_left_alone(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    box.saved_nets += [
        {"name": "wan", "role": "router", "instrument": "MikroTik", "address": "10.0.0.1"},
        {"name": "fan", "role": "fan", "instrument": "custom:fan", "params": {}},
    ]
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a",
                          "--force", "--yes")
    assert {"wan", "fan"} <= set(_by_name(box))


# --------------------------------------------------------------------------- #
# Problems are all reported, and nothing is saved                             #
# --------------------------------------------------------------------------- #

def _apply_text(boxes, tmp_path, text, instruments=None):
    box = boxes.add("a", instruments if instruments is not None else _bench("1"))
    path = tmp_path / "bench.yaml"
    path.write_text(text)
    result, out = _invoke("apply", str(path), "--box", "a")
    return box, result, out


def test_missing_instrument(boxes, tmp_path):
    box, result, out = _apply_text(boxes, tmp_path, (
        "nets:\n  - {name: v, type: power-supply, instrument: Keithley_2281S, channel: 1}\n"))
    assert result.exit_code == 1
    assert "no Keithley_2281S is connected" in out
    assert box.saved_nets == []


def test_two_of_the_same_model_need_an_address(boxes, tmp_path):
    two = _bench("1") + [_bench("2")[0]]
    box, result, out = _apply_text(boxes, tmp_path, (
        "nets:\n  - {name: v, type: power-supply, instrument: Rigol_DP832, channel: 1}\n"),
        two)
    assert result.exit_code == 1
    assert "more than one Rigol_DP832" in out and "Add 'address'" in out

    path = tmp_path / "bench.yaml"
    path.write_text("nets:\n  - {name: v, type: power-supply, instrument: Rigol_DP832, "
                    "channel: 1, address: 'USB0::0x1AB1::0x0E11::DP2::INSTR'}\n")
    result, out = _invoke("apply", str(path), "--box", "a")
    assert result.exit_code == 0, out
    assert box.saved_nets[0]["address"].endswith("DP2::INSTR")


def test_every_problem_is_listed_at_once(boxes, tmp_path):
    box, result, out = _apply_text(boxes, tmp_path, """\
nets:
  - {name: v, type: power-supply, instrument: Rigol_DP832, channel: 9}
  - {name: w, type: power-supply, instrument: Rigol_DP832, channel: 2,
     safety_limits: {max_power: 3}}
  - {name: g, type: gpio, instrument: LabJack_T7, channel: FIO4, safe_state: off}
  - {name: d, type: debug, instrument: J-Link, channel: X, console: nowhere}
""")
    assert result.exit_code == 1
    assert "channel '9' is not valid" in out
    assert "unknown key 'max_power'" in out
    assert "safe_state 'off' is not allowed for gpio" in out
    assert "console 'nowhere' must name a uart net" in out
    assert box.saved_nets == []


def test_duplicate_names_are_refused(boxes, tmp_path):
    box, result, out = _apply_text(boxes, tmp_path, """\
nets:
  - {name: v, type: power-supply, instrument: Rigol_DP832, channel: 1}
  - {name: v, type: power-supply, instrument: Rigol_DP832, channel: 2}
""")
    assert result.exit_code == 1
    assert "Net names must be unique" in out


def test_unknown_keys_are_refused(boxes, tmp_path):
    _box, result, out = _apply_text(boxes, tmp_path, (
        "nets:\n  - {name: v, type: power-supply, instrument: Rigol_DP832, channel: 1, "
        "purpose: main rail}\n"))
    assert result.exit_code == 1
    assert "unknown key(s) purpose" in out


def test_role_is_accepted_for_type(boxes, tmp_path):
    box, result, out = _apply_text(boxes, tmp_path, (
        "nets:\n  - {name: v, role: supply, instrument: Rigol_DP832, channel: 1}\n"))
    assert result.exit_code == 0, out
    assert box.saved_nets[0]["role"] == "power-supply"


def test_a_script_must_stay_in_the_bench_folder(boxes, tmp_path):
    _box, result, out = _apply_text(boxes, tmp_path, (
        "nets:\n  - {name: d, type: debug, instrument: J-Link, channel: X, "
        "script: ../elsewhere.JLinkScript}\n"))
    assert result.exit_code == 1
    assert "inside the bench folder" in out


def test_add_batch_json_is_accepted(boxes, tmp_path):
    box = boxes.add("a", _bench("1"))
    path = tmp_path / "nets.json"
    path.write_text(json.dumps([
        {"name": "v", "role": "power-supply", "channel": "1",
         "address": "USB0::0x1AB1::0x0E11::DP1::INSTR"},
        {"name": "g", "role": "gpio", "channel": "FIO4", "instrument": "LabJack_T7",
         "address": "USB0::0x0CD5::0x0007::471::INSTR", "power_up": "low"},
    ]))
    result, out = _invoke("apply", str(path), "--box", "a")
    assert result.exit_code == 0, out
    nets = _by_name(box)
    assert nets["v"]["instrument"] == "Rigol_DP832"
    assert nets["g"]["power_up"] == "low"


# --------------------------------------------------------------------------- #
# diff                                                                        #
# --------------------------------------------------------------------------- #

def test_diff_reports_and_changes_nothing(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    result, out = _invoke("diff", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 1
    assert "+ vdd" in out
    assert box.saved_nets == []

    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    result, out = _invoke("diff", str(bench_dir / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    assert "match" in out


def test_diff_json(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    _by_name(box)["vdd"]["safety_limits"] = {"max_voltage": 5.0}
    result, out = _invoke("diff", str(bench_dir / "bench.yaml"), "--box", "a", "--json")
    assert result.exit_code == 1
    body = json.loads(result.output)
    assert body["matches"] is False
    assert body["changed"] == [{"name": "vdd", "fields": {"safety_limits": {
        "file": {"max_voltage": 3.6, "max_current": 0.5},
        "box": {"max_voltage": 5.0}}}}]


# --------------------------------------------------------------------------- #
# export                                                                      #
# --------------------------------------------------------------------------- #

def test_export_then_apply_changes_nothing(boxes, bench_dir, tmp_path):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    out_path = tmp_path / "exported" / "bench.yaml"
    out_path.parent.mkdir()
    result, out = _invoke("export", "-o", str(out_path), "--box", "a")
    assert result.exit_code == 0, out
    assert (out_path.parent / "scripts" / "swd.JLinkScript").read_bytes() == \
        (bench_dir / "scripts" / "swd.JLinkScript").read_bytes()

    puts = len([c for c in box.calls if c[0] in ("PUT", "DELETE")])
    result, out = _invoke("apply", str(out_path), "--box", "a")
    assert result.exit_code == 0, out
    assert "already match" in out
    assert len([c for c in box.calls if c[0] in ("PUT", "DELETE")]) == puts

    # ...and it builds the same nets on another Box with the same instruments.
    other = boxes.add("b", _bench("2"))
    result, out = _invoke("apply", str(out_path), "--box", "b")
    assert result.exit_code == 0, out
    result, out = _invoke("diff", str(bench_dir / "bench.yaml"), "--box", "b")
    assert result.exit_code == 0, out
    assert len(other.saved_nets) == 6


def test_export_is_readable(boxes, bench_dir):
    boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    (bench_dir / "scripts" / "swd.JLinkScript").unlink()
    box = boxes.by_name["a"]
    for n in box.saved_nets:
        n.pop("jlink_script", None)
    result, _out = _invoke("export", "--summary", "Motor bench", "--box", "a")
    assert result.exit_code == 0
    doc = yaml.safe_load(result.output)
    assert doc["summary"] == "Motor bench"
    nets = {n["name"]: n for n in doc["nets"]}
    # No addresses: the file is not tied to this Box's units.
    assert all("address" not in n for n in nets.values())
    assert nets["vdd"] == {"name": "vdd", "type": "power-supply",
                           "instrument": "Rigol_DP832", "channel": 1,
                           "attaches_to": ["VDD_3V3"],
                           "safety_limits": {"max_voltage": 3.6, "max_current": 0.5},
                           "safe_state": "off"}
    assert nets["sensor_bus"]["params"] == {"sda_pin": "EIO0", "scl_pin": "EIO1",
                                            "frequency_hz": 400000}
    assert "channel" not in nets["sensor_bus"]
    assert "channel" not in nets["console"]
    assert nets["swd"]["console"] == "console"


def test_export_with_scripts_needs_an_output_file(boxes, bench_dir):
    boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    result, out = _invoke("export", "--box", "a")
    assert result.exit_code == 1
    assert "--output" in out


def test_export_names_the_unit_when_a_box_has_two(boxes, bench_dir):
    box = boxes.add("a", _bench("1") + [_bench("2")[0]])
    box.saved_nets.append({"name": "v", "role": "power-supply",
                           "instrument": "Rigol_DP832", "pin": "1",
                           "address": "USB0::0x1AB1::0x0E11::DP2::INSTR"})
    result, _ = _invoke("export", "--box", "a")
    doc = yaml.safe_load(result.output)
    assert doc["nets"][0]["address"] == "USB0::0x1AB1::0x0E11::DP2::INSTR"


def test_export_leaves_out_router_and_custom_nets(boxes):
    box = boxes.add("a", _bench("1"))
    box.saved_nets += [
        {"name": "wan", "role": "router", "instrument": "MikroTik", "address": "10.0.0.1",
         "location": {"password": "secret"}},
        {"name": "fan", "role": "fan", "instrument": "custom:fan", "params": {}},
    ]
    result, out = _invoke("export", "--box", "a")
    assert result.exit_code == 0
    assert "secret" not in result.output
    assert yaml.safe_load(result.output)["nets"] == []
    assert "Left out 'wan'" in out and "Left out 'fan'" in out


def test_export_leaves_out_descriptions(boxes):
    box = boxes.add("a", _bench("1"))
    box.saved_nets.append({"name": "v", "role": "power-supply",
                           "instrument": "Rigol_DP832", "pin": "1",
                           "address": "USB0::0x1AB1::0x0E11::DP1::INSTR",
                           "purpose": "main rail", "notes": "x"})
    result, _ = _invoke("export", "--box", "a")
    assert "main rail" not in result.output


# --------------------------------------------------------------------------- #
# The CLI's copies of the Box's rules                                         #
# --------------------------------------------------------------------------- #

def _box_constant(path: str, name: str):
    tree = ast.parse((REPO / path).read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return node.value
    raise AssertionError(f"{name} not found in {path}")


def test_safe_state_table_matches_the_box():
    node = _box_constant("box/lager/safe_state.py", "ALLOWED")
    assert ast.literal_eval(node) == bf.SAFE_STATE_ALLOWED


def test_safety_limit_keys_match_the_box():
    path = "box/lager/http_handlers/nets_handler.py"
    ceilings = ast.literal_eval(_box_constant(path, "_SAFETY_CEILING_KEYS"))
    assert ceilings + ("allow_destructive",) == bf.SAFETY_LIMIT_KEYS
    assert "_SAFETY_CEILING_KEYS + ('allow_destructive',)" in \
        (REPO / path).read_text()


# --------------------------------------------------------------------------- #
# uart nets: compared and exported by adapter and port number, not path       #
# --------------------------------------------------------------------------- #

QUAD_ADDR = "USB0::0x0403::0x6011::FTQ::INSTR"


def _quad_bench():
    """The bench plus a two-port uart adapter (ports sorted by interface)."""
    return _bench("1") + [_device(
        "FTDI_FT4232H", QUAD_ADDR, {"uart": ["/dev/ttyUSB5", "/dev/ttyUSB6"]},
        serial="FTQ", tty_paths=["/dev/ttyUSB5", "/dev/ttyUSB6"])]


QUAD_YAML = """\
nets:
  - {name: dut_log, type: uart, instrument: FTDI_FT4232H, channel: 1}
"""


def _quad_box(boxes, tmp_path, record):
    box = boxes.add("a", _quad_bench())
    box.saved_nets.append({"name": "dut_log", "role": "uart",
                           "instrument": "FTDI_FT4232H", "address": QUAD_ADDR,
                           **record})
    (tmp_path / "bench.yaml").write_text(QUAD_YAML)
    return box


def test_uart_port_number_picks_the_adapters_second_port(boxes, tmp_path):
    box = boxes.add("a", _quad_bench())
    (tmp_path / "bench.yaml").write_text(QUAD_YAML)
    result, out = _invoke("apply", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    assert box.saved_nets[0]["pin"] == "/dev/ttyUSB6"


def test_a_uart_path_that_moved_still_matches(boxes, tmp_path):
    # After a reboot the port is /dev/ttyUSB6, but the net still holds the
    # old path. The Box finds the port from usb_identity, so the net works,
    # and the file matches it.
    _quad_box(boxes, tmp_path, {"pin": "/dev/ttyUSB2", "device_path": "/dev/ttyUSB2",
                                "usb_identity": {"vid": "0403", "pid": "6011",
                                                 "serial": "FTQ", "interface": 1}})
    result, out = _invoke("diff", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    result, out = _invoke("apply", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    assert "already match" in out


def test_a_stale_uart_path_that_is_now_another_port_does_not_win(boxes, tmp_path):
    # Seen on a real Box: the ports were numbered again, and the saved path
    # (/dev/ttyUSB5) is now the adapter's first port, while the net's USB
    # identity, which the Box opens, says its second. Port 1, not 0.
    _quad_box(boxes, tmp_path, {"pin": "/dev/ttyUSB5",
                                "usb_identity": {"vid": "0403", "pid": "6011",
                                                 "serial": "FTQ", "interface": 1}})
    result, out = _invoke("diff", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    result, _ = _invoke("export", "--box", "a")
    assert yaml.safe_load(result.output)["nets"] == [
        {"name": "dut_log", "type": "uart", "instrument": "FTDI_FT4232H", "channel": 1}]


def test_a_uart_net_saved_by_serial_matches_and_exports(boxes, tmp_path):
    box = _quad_box(boxes, tmp_path, {"pin": "FTQ", "channel": "1"})
    result, out = _invoke("diff", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out
    result, _ = _invoke("export", "--box", "a")
    assert yaml.safe_load(result.output)["nets"] == [
        {"name": "dut_log", "type": "uart", "instrument": "FTDI_FT4232H", "channel": 1}]
    assert len(box.saved_nets) == 1


def test_add_alls_channel_0_does_not_hide_the_second_port(boxes, tmp_path):
    # `add-all` stores channel "0" for every port; the path says port 1.
    _quad_box(boxes, tmp_path, {"pin": "/dev/ttyUSB6", "channel": "0"})
    result, out = _invoke("diff", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 0, out


def test_a_different_uart_port_is_a_difference(boxes, tmp_path):
    _quad_box(boxes, tmp_path, {"pin": "/dev/ttyUSB5"})
    result, out = _invoke("diff", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 1
    assert "uart port: Box 0, file 1" in out


def test_a_uart_port_that_cannot_be_told_is_reported_and_left_out(boxes, tmp_path):
    # A stale path with no USB identity: nothing says which port it was.
    _quad_box(boxes, tmp_path, {"pin": "/dev/ttyUSB2"})
    result, out = _invoke("diff", str(tmp_path / "bench.yaml"), "--box", "a")
    assert result.exit_code == 1
    assert "uart port: Box unknown, file 1" in out
    result, out = _invoke("export", "--box", "a")
    assert yaml.safe_load(result.output)["nets"] == []
    assert "Left out 'dut_log'" in out


def test_force_rewrites_a_uart_net_with_the_current_path(boxes, tmp_path):
    box = _quad_box(boxes, tmp_path, {"pin": "/dev/ttyUSB5",
                                      "usb_identity": {"interface": 0}})
    result, out = _invoke("apply", str(tmp_path / "bench.yaml"), "--box", "a",
                          "--force", "--yes")
    assert result.exit_code == 0, out
    net = box.saved_nets[0]
    assert net["pin"] == "/dev/ttyUSB6"
    assert "usb_identity" not in net  # the Box takes the new one from the path


# --------------------------------------------------------------------------- #
# Identical uart adapters, told apart by switching their hub ports            #
# --------------------------------------------------------------------------- #

from test.unit.cli.nets_http_fake import FakeResponse  # noqa: E402

HUB = _device("Acroname_8Port", "USB0::0x24FF::0x0013::HUB1::INSTR",
              {"usb": [str(n) for n in range(8)]})
# Clones: same VID:PID and no serial, so the same address.
CLONE_ADDR = "USB0::0x1A86::0x7523::::INSTR"


def _clone(tty):
    return _device("FTDI_FT232R", CLONE_ADDR, {"uart": [tty]}, serial=None,
                   tty_paths=[tty])


class HubBox(FakeBoxHTTP):
    """A Box whose two clone adapters are powered from hub ports 1 and 2."""

    def __init__(self, on=(True, True), wired=None):
        super().__init__([HUB])
        self.port_on = {"1": on[0], "2": on[1]}
        # hub channel -> the adapter it powers (None: nothing plugged in)
        self.wired = wired or {"1": _clone("/dev/ttyUSB7"), "2": _clone("/dev/ttyUSB3")}
        self.switches = []

    @property
    def instruments(self):
        return [HUB] + [dev for ch, dev in self.wired.items()
                        if dev is not None and self.port_on[ch]]

    @instruments.setter
    def instruments(self, value):
        pass

    def _route(self, method, path, body, params):
        if method == "POST" and path == "/usb/command":
            net = next((n for n in self.saved_nets if n["name"] == body["netname"]
                        and n["role"] == "usb"), None)
            if net is None:
                return FakeResponse(404, {"success": False, "error": "USB net not found"})
            ch = str(net["pin"])
            if body["action"] in ("enable", "disable"):
                self.port_on[ch] = body["action"] == "enable"
                self.switches.append((body["netname"], body["action"]))
            return FakeResponse(200, {"success": True, "state":
                                      "enabled" if self.port_on[ch] else "disabled"})
        return super()._route(method, path, body, params)


HUB_YAML = """\
nets:
  - {name: hub_port_1, type: usb, instrument: Acroname_8Port, channel: 1}
  - {name: hub_port_2, type: usb, instrument: Acroname_8Port, channel: 2}
  - {name: dut_console, type: uart, instrument: FTDI_FT232R, usb: hub_port_1,
     params: {baudrate: 115200}}
  - {name: modem_uart, type: uart, instrument: FTDI_FT232R, usb: hub_port_2}
"""


@pytest.fixture
def no_waiting():
    with patch.object(nets_mod, "_SWITCH_SETTLE_S", 0), \
            patch.object(nets_mod, "_SWITCH_APPEAR_TIMEOUT_S", 0), \
            patch.object(nets_mod, "_SWITCH_POLL_S", 0):
        yield


def _hub_apply(boxes, tmp_path, box, *extra, text=HUB_YAML, input=None):
    boxes.by_name["a"] = box
    (tmp_path / "bench.yaml").write_text(text)
    return _invoke("apply", str(tmp_path / "bench.yaml"), "--box", "a", *extra,
                   input=input)


def test_identical_adapters_are_told_apart_by_their_hub_ports(boxes, tmp_path, no_waiting):
    box = HubBox()
    result, out = _hub_apply(boxes, tmp_path, box, "--yes")
    assert result.exit_code == 0, out
    nets = _by_name(box)
    assert nets["dut_console"]["pin"] == "/dev/ttyUSB7"
    assert nets["modem_uart"]["pin"] == "/dev/ttyUSB3"
    assert nets["dut_console"]["usb_net"] == "hub_port_1"
    assert nets["dut_console"]["params"] == {"baudrate": 115200}
    assert not any(k.startswith("_") for n in box.saved_nets for k in n)
    # Both ports off, then on one at a time; they were on, so they stay on.
    assert box.switches[:2] == [("hub_port_1", "disable"), ("hub_port_2", "disable")]
    assert box.switches[2:4] == [("hub_port_1", "enable"), ("hub_port_2", "enable")]
    assert box.port_on == {"1": True, "2": True}


def test_each_net_is_saved_while_its_adapter_is_the_only_new_one(boxes, tmp_path,
                                                                  no_waiting):
    box = HubBox()
    seen = []
    put = box._route

    def record_ports(method, path, body, params):
        if method == "PUT" and body.get("role") == "uart":
            seen.append((body["name"], dict(box.port_on)))
        return put(method, path, body, params)

    box._route = record_ports
    _hub_apply(boxes, tmp_path, box, "--yes")
    assert seen == [("dut_console", {"1": True, "2": False}),
                    ("modem_uart", {"1": True, "2": True})]


def test_ports_that_were_off_are_turned_off_again(boxes, tmp_path, no_waiting):
    box = HubBox(on=(False, True))
    result, out = _hub_apply(boxes, tmp_path, box, "--yes")
    assert result.exit_code == 0, out
    assert box.port_on == {"1": False, "2": True}
    assert _by_name(box)["dut_console"]["pin"] == "/dev/ttyUSB7"


def test_switching_asks_first(boxes, tmp_path, no_waiting):
    box = HubBox()
    result, out = _hub_apply(boxes, tmp_path, box, input="n\n")
    assert result.exit_code != 0
    assert "hub_port_1, hub_port_2" in out
    assert box.switches == []
    assert not any(n["role"] == "uart" for n in box.saved_nets)


def test_an_adapter_that_does_not_appear_stops_apply_and_restores_ports(
        boxes, tmp_path, no_waiting):
    box = HubBox(wired={"1": _clone("/dev/ttyUSB7"), "2": None})
    result, out = _hub_apply(boxes, tmp_path, box, "--yes")
    assert result.exit_code != 0
    assert "No FTDI_FT232R appeared when hub port 'hub_port_2' was turned on" in out
    assert "modem_uart" not in _by_name(box)
    assert box.port_on == {"1": True, "2": True}


def test_applying_again_switches_nothing(boxes, tmp_path, no_waiting):
    box = HubBox()
    _hub_apply(boxes, tmp_path, box, "--yes")
    box.switches.clear()
    result, out = _hub_apply(boxes, tmp_path, box)
    assert result.exit_code == 0, out
    assert "already match" in out
    assert box.switches == []


def test_applying_again_with_the_ports_off_switches_nothing(boxes, tmp_path, no_waiting):
    box = HubBox()
    _hub_apply(boxes, tmp_path, box, "--yes")
    for net in box.saved_nets:  # what the Box records when a uart net is saved
        if net["role"] == "uart":
            net["usb_identity"] = {"vid": "1a86", "pid": "7523", "serial": None,
                                   "interface": 0}
    box.port_on = {"1": False, "2": False}
    box.switches.clear()
    result, out = _hub_apply(boxes, tmp_path, box)
    assert result.exit_code == 0, out
    assert box.switches == []


def test_one_adapter_with_a_hub_port_is_not_switched(boxes, tmp_path, no_waiting):
    box = HubBox(wired={"1": _clone("/dev/ttyUSB7"), "2": None})
    text = """\
nets:
  - {name: hub_port_1, type: usb, instrument: Acroname_8Port, channel: 1}
  - {name: dut_console, type: uart, instrument: FTDI_FT232R, usb: hub_port_1}
"""
    result, out = _hub_apply(boxes, tmp_path, box, text=text)
    assert result.exit_code == 0, out
    assert box.switches == []
    assert _by_name(box)["dut_console"]["usb_net"] == "hub_port_1"


def test_identical_adapters_without_hub_ports_are_refused(boxes, tmp_path):
    box = HubBox()
    text = """\
nets:
  - {name: dut_console, type: uart, instrument: FTDI_FT232R}
"""
    result, out = _hub_apply(boxes, tmp_path, box, text=text)
    assert result.exit_code != 0
    assert "more than one FTDI_FT232R" in out
    assert "add 'usb' naming the hub port" in out


def test_usb_must_name_a_usb_net_in_the_file(boxes, tmp_path):
    box = HubBox()
    text = """\
nets:
  - {name: dut_console, type: uart, instrument: FTDI_FT232R, usb: nowhere}
  - {name: g, type: gpio, instrument: Acroname_8Port, channel: 1, usb: nowhere}
"""
    result, out = _hub_apply(boxes, tmp_path, box, text=text)
    assert result.exit_code != 0
    assert "usb 'nowhere' must name a usb net in this file" in out
    assert "only uart nets take 'usb'" in out


def test_export_writes_the_hub_port_and_no_address(boxes, tmp_path, no_waiting):
    box = HubBox()
    _hub_apply(boxes, tmp_path, box, "--yes")
    result, out = _invoke("export", "--box", "a")
    assert result.exit_code == 0, out
    nets = {n["name"]: n for n in yaml.safe_load(result.output)["nets"]}
    assert nets["dut_console"]["usb"] == "hub_port_1"
    assert "address" not in nets["dut_console"]
    assert "address" not in nets["modem_uart"]


def test_export_warns_about_twin_adapters_with_no_hub_port(boxes):
    box = boxes.add("a", [])
    box.instruments = [_clone("/dev/ttyUSB7"), _clone("/dev/ttyUSB3")]
    box.saved_nets.append({"name": "dut_console", "role": "uart",
                           "instrument": "FTDI_FT232R", "address": CLONE_ADDR,
                           "pin": "/dev/ttyUSB3"})
    result, out = _invoke("export", "--box", "a")
    assert result.exit_code == 0
    assert "Add 'usb' naming the hub port" in out


def test_the_id_net_is_left_alone_by_apply_force_and_export(boxes, bench_dir):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a")
    box.saved_nets.append({"name": "id", "role": "id", "instrument": "Virtual_ID",
                           "params": {"source": "virtual", "bench_uid": "3f9a1c0b77e2"}})
    result, out = _invoke("apply", str(bench_dir / "bench.yaml"), "--box", "a",
                          "--force", "--yes")
    assert result.exit_code == 0, out
    assert "id" in _by_name(box)
    for n in box.saved_nets:
        n.pop("jlink_script", None)
    result, out = _invoke("export", "--box", "a")
    assert all(n["name"] != "id" for n in yaml.safe_load(result.output)["nets"])


# --------------------------------------------------------------------------- #
# usb_device: a serial port on the DUT's own USB connection                    #
# --------------------------------------------------------------------------- #

DUT_YAML = """\
nets:
  - {name: dut_cli, type: uart, usb_device: "1915:520F", params: {baudrate: 115200}}
"""

# As `lager nets add NAME uart /dev/serial/by-id/... ADDR` saves it by hand.
BY_ID = "/dev/serial/by-id/usb-ACME_DUT_CLI-if00"
BY_HAND = {"name": "dut_cli", "role": "uart", "instrument": "Unknown_UART_Device",
           "address": "ACME DUT CLI", "pin": BY_ID, "device_path": BY_ID,
           "params": {"baudrate": 115200}}
LIVE = {"vid": "1915", "pid": "520f", "serial": "A1", "port_path": "1-2.4",
        "interface": 0}


def _dut_file(tmp_path, text=DUT_YAML):
    (tmp_path / "bench.yaml").write_text(text)
    return str(tmp_path / "bench.yaml")


def test_usb_device_is_saved_by_model_with_no_device_connected(boxes, tmp_path):
    # The scan has no such device: the DUT can be off when the file is applied.
    box = boxes.add("a", _bench("1"))
    result, out = _invoke("apply", _dut_file(tmp_path), "--box", "a")
    assert result.exit_code == 0, out
    net = box.saved_nets[0]
    assert net["instrument"] == bf.USB_DEVICE_INSTRUMENT
    assert net["usb_identity"] == {"vid": "1915", "pid": "520f", "serial": None,
                                   "port_path": None, "interface": None,
                                   "match": "model"}
    assert net["params"] == {"baudrate": 115200}
    # Applying again, and on a Box with other instruments, changes nothing.
    result, out = _invoke("apply", _dut_file(tmp_path), "--box", "a")
    assert result.exit_code == 0 and "already match" in out, out
    result, out = _invoke("diff", _dut_file(tmp_path), "--box", "a")
    assert result.exit_code == 0, out


def test_usb_device_exports_and_applies_back_with_no_change(boxes, tmp_path):
    box = boxes.add("a", _bench("1"))
    _invoke("apply", _dut_file(tmp_path, DUT_YAML.replace(
        'params:', 'channel: 2, params:')), "--box", "a")
    assert box.saved_nets[0]["usb_identity"]["interface"] == 2
    result, _ = _invoke("export", "--box", "a")
    assert yaml.safe_load(result.output)["nets"] == [
        {"name": "dut_cli", "type": "uart", "usb_device": "1915:520f", "channel": 2,
         "params": {"baudrate": 115200}}]
    (tmp_path / "again.yaml").write_text(result.output)
    result, out = _invoke("diff", str(tmp_path / "again.yaml"), "--box", "a")
    assert result.exit_code == 0, out


def test_a_net_saved_by_hand_with_a_by_id_path_exports_as_usb_device(boxes, tmp_path):
    # The Box says which USB device the path is on now (live_identity).
    box = boxes.add("a", _bench("1"))
    box.saved_nets.append({**BY_HAND, "live_path": "/dev/ttyACM0",
                           "live_identity": LIVE})
    result, out = _invoke("export", "--box", "a")
    assert yaml.safe_load(result.output)["nets"] == [
        {"name": "dut_cli", "type": "uart", "usb_device": "1915:520f",
         "params": {"baudrate": 115200}}]
    assert "Left out" not in out
    # The file matches the net as it is: nothing to change, nothing replaced.
    result, out = _invoke("apply", _dut_file(tmp_path), "--box", "a")
    assert result.exit_code == 0 and "already match" in out, out
    assert box.saved_nets[0]["pin"] == BY_ID


def test_a_by_hand_net_whose_device_is_unplugged_cannot_be_exported(boxes, tmp_path):
    box = boxes.add("a", _bench("1"))
    box.saved_nets.append({**BY_HAND, "live_path": None})
    result, out = _invoke("export", "--box", "a")
    assert "name: dut_cli" not in out
    assert "Left out 'dut_cli'" in out and "usb_device: VID:PID" in out
    assert "not connected now" in out
    result, out = _invoke("diff", _dut_file(tmp_path), "--box", "a")
    assert result.exit_code == 1
    assert "usb device: Box unknown (not connected), file 1915:520f" in out


def test_force_replaces_a_by_hand_net_with_the_model_identity(boxes, tmp_path):
    box = boxes.add("a", _bench("1"))
    box.saved_nets.append({**BY_HAND, "live_path": None})
    result, out = _invoke("apply", _dut_file(tmp_path), "--box", "a", "--force", "--yes")
    assert result.exit_code == 0, out
    net = box.saved_nets[0]
    assert net["usb_identity"]["match"] == "model"
    assert net["pin"] == "usb:1915:520f" and "device_path" not in net
    assert "live_path" not in net and "live_identity" not in net


def test_a_different_usb_device_is_a_difference(boxes, tmp_path):
    box = boxes.add("a", _bench("1"))
    box.saved_nets.append({**BY_HAND, "live_identity": {**LIVE, "pid": "0001"}})
    result, out = _invoke("diff", _dut_file(tmp_path), "--box", "a")
    assert result.exit_code == 1
    assert "usb device: Box 1915:0001, file 1915:520f" in out


def test_a_by_id_path_on_a_scanned_adapter_is_not_a_usb_device(boxes, tmp_path):
    # An adapter the Box knows stays an instrument net, whatever its path.
    box = boxes.add("a", _bench("1"))
    box.saved_nets.append({"name": "console", "role": "uart",
                           "instrument": "FTDI_FT232R",
                           "address": "USB0::0x0403::0x6001::FT1::INSTR",
                           "pin": "/dev/ttyUSB-1", "live_identity": LIVE})
    result, _ = _invoke("export", "--box", "a")
    assert yaml.safe_load(result.output)["nets"] == [
        {"name": "console", "type": "uart", "instrument": "FTDI_FT232R"}]


@pytest.mark.parametrize("entry, message", [
    ('{name: n, type: uart, usb_device: "JUUL SD4"}', "vendor and product ID"),
    ('{name: n, type: uart, usb_device: 1915}', "vendor and product ID"),
    ('{name: n, type: uart, usb_device: "1915:520f", instrument: FTDI_FT232R}',
     "give 'usb_device' or 'instrument', not both"),
    ('{name: n, type: gpio, usb_device: "1915:520f"}', "only uart nets take 'usb_device'"),
    ('{name: n, type: uart, usb_device: "1915:520f", channel: A}', "USB interface number"),
    ('{name: n, type: uart, usb_device: "1915:520f", params: {sda_pin: FIO0}}',
     "unknown params key(s) sda_pin"),
    ('{name: n, type: uart}', "or 'usb_device' for the DUT's own USB serial port"),
])
def test_usb_device_mistakes_are_refused(boxes, tmp_path, entry, message):
    box = boxes.add("a", _bench("1"))
    result, out = _invoke("apply", _dut_file(tmp_path, f"nets:\n  - {entry}\n"),
                          "--box", "a")
    assert result.exit_code != 0
    assert message in out, out
    assert box.saved_nets == []


def test_model_identity_marker_matches_the_box():
    text = (REPO / "box/lager/devices/serial_id.py").read_text()
    assert f'MATCH_MODEL = "{bf._MATCH_MODEL}"' in text
