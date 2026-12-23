# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""``lager.yaml``: parsing, finding it, reading it from the main branch, ``lager id
check`` and ``export``, and ``lager id`` explaining a box's UIDs.

Every repository here is a real one, built with git in a temporary folder.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess

import pytest
from click.testing import CliRunner
from unittest.mock import patch

from cli import registry
from cli.errors import LagerError

id_mod = importlib.import_module("cli.commands.box.id")
nets_mod = importlib.import_module("cli.commands.box.nets")
from test.unit.cli.nets_http_fake import FakeBoxHTTP, FakeResponse  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

BENCH = "3f9a1c0b77e2"
DUT = "77aa01c3d2e4"
BENCH_YAML = """\
summary: Motor controller bench
nets:
  - {name: vdd, type: power-supply, instrument: Rigol_DP832, channel: 1}
  - {name: swd, type: debug, instrument: J-Link, channel: STM32F407VG,
     script: scripts/swd.JLinkScript}
"""
DP832 = {"name": "Rigol_DP832", "address": "USB0::0x1AB1::0x0E11::DP1::INSTR",
         "channels": {"power-supply": ["1", "2", "3"]}}
JLINK = {"name": "J-Link", "address": "USB0::0x1366::0x0101::JL1::INSTR",
         "channels": {"debug": ["DEVICE_TYPE"]}}


def git(cwd, *args):
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def commit(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path):
    """A project: one bench and one DUT, pinned, and a clone of it (origin/HEAD set)."""
    origin = str(tmp_path / "origin")
    os.makedirs(origin)
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "t@example.com")
    git(origin, "config", "user.name", "t")
    write(origin, "README.md", "project\n")
    first = commit(origin, "start")
    write(origin, "benches/motor-bench/bench.yaml", BENCH_YAML)
    write(origin, "benches/motor-bench/scripts/swd.JLinkScript", "void ResetTarget(void) {}\n")
    write(origin, "benches/motor-bench/README.md", "How the motor bench works.\n")
    write(origin, "hardware/board-x/board-x.SchDoc", "altium\n")
    write(origin, "hardware/board-x/board-x.pdf", "pdf\n")
    pinned = commit(origin, "bench and board")
    write(origin, "lager.yaml",
          f"benches:\n  {BENCH}: {{path: benches/motor-bench, rev: {pinned[:12]}}}\n"
          f"duts:\n  {DUT}: {{path: hardware/board-x, rev: {pinned[:12]}}}\n")
    commit(origin, "registry")
    clone = str(tmp_path / "work")
    git(str(tmp_path), "clone", "-q", origin, clone)
    git(clone, "config", "user.email", "t@example.com")
    git(clone, "config", "user.name", "t")
    return {"origin": origin, "root": clone, "first": first, "pinned": pinned}


# --- parsing ------------------------------------------------------------------

def test_parse():
    entries, problems = registry.parse(
        f"benches:\n  {BENCH}: {{path: benches/a, rev: abc1234}}\nduts:\n"
        f"  {DUT}: {{path: hardware/b/, rev: v1.2}}\n")
    assert problems == []
    assert entries[BENCH].path == "benches/a" and entries[BENCH].kind == "benches"
    assert entries[DUT].path == "hardware/b" and entries[DUT].rev == "v1.2"


def test_a_uid_of_digits_stays_text():
    entries, problems = registry.parse("benches:\n  012345678901: {path: b, rev: 0001}\n")
    assert problems == [] and "012345678901" in entries
    assert entries["012345678901"].rev == "0001"


def test_a_uid_listed_twice_names_both_lines():
    _e, problems = registry.parse(
        f"benches:\n  {BENCH}: {{path: a, rev: r1}}\n  {BENCH}: {{path: b, rev: r2}}\n")
    assert len(problems) == 1
    assert f"UID {BENCH} is listed again (first on line 2)" in problems[0]
    assert "line 3" in problems[0]


def test_a_uid_in_both_sections():
    _e, problems = registry.parse(
        f"benches:\n  {BENCH}: {{path: a, rev: r}}\nduts:\n  {BENCH}: {{path: b, rev: r}}\n")
    assert any("a UID names one bench or DUT" in p for p in problems)


@pytest.mark.parametrize("text, says", [
    ("benches:\n  abc: {path: a, rev: r}\n", "is not a UID"),
    (f"benches:\n  {BENCH}: {{path: a}}\n", "'rev' is required"),
    (f"benches:\n  {BENCH}: {{rev: r}}\n", "'path' is required"),
    (f"benches:\n  {BENCH}: {{path: ../elsewhere, rev: r}}\n", "inside the repository"),
    (f"benches:\n  {BENCH}: {{path: a, rev: r, owner: me}}\n", "unknown key(s) owner"),
    ("boards: {}\n", "unknown key(s) boards"),
    ("benches: [1, 2]\n", "must be a mapping"),
    ("benches: {: \n", "not valid YAML"),
])
def test_problems_are_named(text, says):
    _e, problems = registry.parse(text)
    assert any(says in p for p in problems), problems


def test_empty_sections():
    assert registry.parse("benches:\nduts:\n") == ({}, [])


# --- finding and reading it ---------------------------------------------------

def test_found_from_a_subfolder(project):
    sub = os.path.join(project["root"], "benches", "motor-bench")
    root, rel = registry.find_registry(sub)
    assert os.path.realpath(root) == os.path.realpath(project["root"])
    assert rel == "lager.yaml"


def test_not_in_a_repository(tmp_path):
    assert registry.find_registry(str(tmp_path)) is None


def test_never_looks_above_the_repository(tmp_path):
    write(str(tmp_path), "lager.yaml", "benches: {}\n")
    inner = str(tmp_path / "inner")
    os.makedirs(inner)
    git(inner, "init", "-q", "-b", "main")
    root, rel = registry.find_registry(inner)
    assert rel == "lager.yaml"
    assert not os.path.exists(os.path.join(root, rel))


def test_read_from_the_main_branch_as_last_fetched(project):
    reg = registry.load(project["root"])
    assert reg.ref == "origin/main"
    assert reg.commit == git(project["root"], "rev-parse", "origin/main")
    assert set(reg.entries) == {BENCH, DUT}
    assert reg.source.startswith("origin/main @ ")


def test_an_agent_on_an_old_branch_gets_the_current_bench(project):
    root = project["root"]
    git(root, "checkout", "-q", "-b", "old-work", project["first"])
    assert not os.path.exists(os.path.join(root, "lager.yaml"))
    reg = registry.load(root)
    assert reg.lookup(BENCH, "benches").path == "benches/motor-bench"
    with pytest.raises(LagerError):
        registry.load(root, working_copy=True)


def test_an_unpushed_local_change_is_not_read_by_default(project):
    root = project["root"]
    write(root, "lager.yaml", f"benches:\n  {BENCH}: {{path: benches/other, rev: main}}\n")
    commit(root, "local only")
    assert registry.load(root).lookup(BENCH, "benches").path == "benches/motor-bench"
    assert registry.load(root, ref="main").lookup(BENCH, "benches").path == "benches/other"
    assert registry.load(root, working_copy=True).lookup(BENCH, "benches").path == \
        "benches/other"


def test_without_a_remote_the_local_main_is_used(project):
    reg = registry.load(project["origin"])
    assert reg.ref == "main" and BENCH in reg.entries


def test_an_unknown_ref(project):
    with pytest.raises(LagerError, match="not a branch, tag or commit"):
        registry.load(project["root"], ref="no-such-branch")


# --- lager id check -------------------------------------------------------------

def test_check_passes(project):
    result = registry.check(registry.load(project["root"]))
    assert result.errors == [] and result.warnings == [] and result.checked == 2


def test_check_reads_each_folder_at_its_revision(project):
    origin, root = project["origin"], project["root"]
    git(origin, "mv", "benches/motor-bench", "benches/motor-bench-v2")
    commit(origin, "rename the bench folder")
    git(root, "fetch", "-q")
    assert not registry.path_exists(root, "origin/main", "benches/motor-bench")
    assert registry.check(registry.load(root)).errors == []


def test_check_finds_every_problem(project):
    root = project["root"]
    write(root, "lager.yaml",
          f"benches:\n"
          f"  {BENCH}: {{path: benches/motor-bench, rev: {project['first'][:12]}}}\n"
          f"  aaaaaaaaaaaa: {{path: benches/motor-bench, rev: deadbeef}}\n"
          f"duts:\n"
          f"  {DUT}: {{path: hardware/missing, rev: {project['pinned'][:12]}}}\n")
    result = registry.check(registry.load(root, working_copy=True))
    text = "\n".join(result.errors)
    assert "does not exist at" in text            # the bench folder before it existed
    assert "revision 'deadbeef' is not in this repository" in text
    assert "hardware/missing does not exist" in text


def test_check_validates_the_bench_file_and_its_scripts(project):
    root = project["root"]
    write(root, "benches/broken/bench.yaml", "nets:\n  - {name: a, type: gpio}\n"
                                             "  - {name: b, type: debug, instrument: J-Link, "
                                             "script: scripts/missing.JLinkScript}\n")
    rev = commit(root, "a broken bench")
    write(root, "lager.yaml", f"benches:\n  {BENCH}: {{path: benches/broken, rev: {rev}}}\n")
    errors = "\n".join(registry.check(registry.load(root, working_copy=True)).errors)
    assert "'instrument' is required" in errors


def test_check_warns_about_altium_files_without_a_pdf(project):
    root = project["root"]
    os.remove(os.path.join(root, "hardware/board-x/board-x.pdf"))
    rev = commit(root, "drop the pdf")
    write(root, "lager.yaml", f"duts:\n  {DUT}: {{path: hardware/board-x, rev: {rev}}}\n")
    result = registry.check(registry.load(root, working_copy=True))
    assert result.errors == []
    assert any("board-x.SchDoc has no PDF export" in w for w in result.warnings)


def test_export_writes_the_pinned_folder_not_the_working_copy(project, tmp_path):
    root = project["root"]
    write(root, "benches/motor-bench/README.md", "Changed since it was pinned.\n")
    commit(root, "later edit")
    reg = registry.load(root)
    folder = registry.export_folder(root, reg.entries[BENCH].rev, "benches/motor-bench",
                                    str(tmp_path / "out"))
    with open(os.path.join(folder, "README.md")) as f:
        assert f.read() == "How the motor bench works.\n"
    assert os.path.exists(os.path.join(folder, "scripts", "swd.JLinkScript"))


# --- lager id inside the project -------------------------------------------------

class IdBox(FakeBoxHTTP):
    def __init__(self, bench=BENCH, dut=DUT):
        super().__init__([DP832, JLINK])
        self.uids = {"bench": bench, "dut": dut}

    def _route(self, method, path, body, params):
        if path == "/id" and method == "GET":
            return FakeResponse(200, {"success": True, "net": "id", "source": "virtual",
                                      **self.uids})
        return super()._route(method, path, body, params)


@pytest.fixture
def box(project, monkeypatch):
    monkeypatch.chdir(project["root"])
    fake = IdBox()
    with patch("requests.request", fake.request), \
            patch.object(id_mod, "resolve_box_locked", lambda ctx, b, name: "b"), \
            patch.object(nets_mod, "_resolve_box", lambda ctx, name, **kw: "b"), \
            patch.object(nets_mod, "_forget_cached_debug_nets", lambda b: None):
        yield fake


def _invoke(*args):
    result = CliRunner().invoke(id_mod.id_, list(args), catch_exceptions=False)
    try:
        stderr = result.stderr
    except ValueError:
        stderr = ""
    return result, result.output + (stderr if stderr not in result.output else "")


def test_lager_id_explains_the_box(box, project):
    result, out = _invoke()
    assert result.exit_code == 0, out
    assert f"Bench:    {BENCH} -> benches/motor-bench @ {project['pinned'][:12]}" in out
    assert f"DUT:      {DUT} -> hardware/board-x @ {project['pinned'][:12]}" in out
    assert "Summary:  Motor controller bench" in out
    assert "Registry: origin/main @ " in out
    assert "Nets:     2 defined, 0 match the box" in out
    assert "not on the box: vdd, swd" in out


def test_from_lager_id_to_created_nets_with_nothing_else(box, project, tmp_path):
    """The phase's goal: an agent goes from `lager id` to created nets."""
    result, out = _invoke("--json")
    info = json.loads(result.output)
    assert info["nets"]["missing"] == ["vdd", "swd"]
    result, out = _invoke("export", "--to", str(tmp_path / "files"), "--json")
    assert result.exit_code == 0, out
    bench_folder = next(e["folder"] for e in json.loads(result.output)["exported"]
                        if e["kind"] == "benches")
    nets_result = CliRunner().invoke(
        nets_mod.nets, ["apply", os.path.join(bench_folder, "bench.yaml"), "--box", "b"],
        catch_exceptions=False)
    assert nets_result.exit_code == 0, nets_result.output
    result, out = _invoke("--json")
    assert json.loads(result.output)["nets"]["match"] == 2


def test_a_uid_not_in_the_registry(box):
    box.uids["dut"] = "0123456789ab"
    result, out = _invoke()
    assert result.exit_code == 0
    assert "The DUT UID 0123456789ab is not in lager.yaml" in out
    assert "Add it under duts:" in out


def test_a_missing_instrument_is_named(box):
    box.instruments = [JLINK]
    result, out = _invoke()
    assert "no Rigol_DP832 is connected" in out


def test_no_nets_skips_the_comparison(box):
    result, out = _invoke("--no-nets")
    assert "Nets:" not in out
    assert box.calls == [c for c in box.calls if c[1] != "/instruments/list"]


def test_lager_id_check_cli(box, project):
    result, out = _invoke("check")
    assert result.exit_code == 0, out
    assert "2 entries OK" in out
    write(project["root"], "lager.yaml", f"benches:\n  {BENCH}: {{path: nope, rev: main}}\n")
    result, out = _invoke("check", "--working-copy")
    assert result.exit_code == 1
    assert "nope does not exist at main" in out


def test_lager_id_export_by_uid_needs_no_box(project, monkeypatch, tmp_path):
    monkeypatch.chdir(project["root"])
    with patch.object(id_mod, "resolve_box_locked",
                      side_effect=AssertionError("no box needed")):
        result, out = _invoke("export", "--uid", DUT, "--to", str(tmp_path / "x"))
    assert result.exit_code == 0, out
    assert os.path.exists(tmp_path / "x" / "hardware" / "board-x" / "board-x.SchDoc")


# --- the example project in the docs ------------------------------------------

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "..", "..", "docs", "examples",
                       "lager-project")


def test_the_docs_example_registry_is_valid():
    with open(os.path.join(EXAMPLE, "lager.yaml")) as f:
        entries, problems = registry.parse(f.read())
    assert problems == []
    for entry in entries.values():
        assert os.path.isdir(os.path.join(EXAMPLE, entry.path)), entry.path


def test_the_docs_example_bench_file_applies_to_a_box_with_its_instruments():
    from cli.commands.box import bench_file as bf
    bench = bf.load(os.path.join(EXAMPLE, "benches", "motor-bench", "bench.yaml"))
    scan = [
        {"name": "Rigol_DP832", "address": "USB0::0x1AB1::0x0E11::DP1::INSTR",
         "channels": {"power-supply": ["1", "2", "3"]}},
        {"name": "LabJack_T7", "address": "USB0::0x0CD5::0x0007::470012345::INSTR",
         "channels": {"gpio": ["FIO4"], "i2c": ["FIO4-FIO5"]}},
        {"name": "FTDI_FT232R", "address": "USB0::0x0403::0x6001::FT1::INSTR",
         "channels": {"uart": ["/dev/ttyUSB0"]}, "tty_paths": ["/dev/ttyUSB0"]},
        {"name": "J-Link", "address": "USB0::0x1366::0x0101::JL1::INSTR",
         "channels": {"debug": ["DEVICE_TYPE"]}},
    ]
    resolved = bf.resolve(bench, scan)
    assert resolved.problems == []
    assert len(resolved.records) == 6
