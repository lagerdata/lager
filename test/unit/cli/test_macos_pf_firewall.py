# Copyright 2024 Lager Data LLC
# SPDX-License-Identifier: Apache-2.0
"""The pf firewall a remote Mac install puts in front of the Box's ports."""

import plistlib
import shlex
from types import SimpleNamespace
from unittest import mock

import pytest

from cli.commands.utility import _remote_macos
from cli.deployment import macos_box

PORTS = "{ 9000, 8301, 8100, 8765, 8085 }"
LAN = ["10.1.0.0/16", "fd00::/8"]


def test_the_ruleset_allows_loopback_the_containers_and_the_allowlist_then_blocks_the_rest():
    rules = macos_box.render_pf_anchor(LAN)
    lines = [line for line in rules.splitlines() if not line.startswith("#")]
    assert lines == [
        f"pass in quick on lo0 proto tcp to any port {PORTS}",
        ("pass in quick proto tcp from { 192.168.65.0/24, 10.1.0.0/16, fd00::/8 } "
         f"to any port {PORTS}"),
        f"block drop in quick proto tcp to any port {PORTS}",
    ]


def test_the_ruleset_covers_every_published_port_and_allows_no_network_by_itself():
    rules = macos_box.render_pf_anchor(["10.1.0.0/16"])
    for host, _container in macos_box.PUBLISHED_PORTS:
        assert str(host) in rules
    # Only the container network is built in: no VPN range is assumed.
    assert "100.64." not in rules and "fd7a:" not in rules
    assert not hasattr(macos_box, "PF_DEFAULT_ALLOWED")
    assert rules.splitlines()[-1].startswith("block drop in quick")


def test_an_empty_allowlist_keeps_loopback_and_the_containers_open():
    lines = macos_box.render_pf_anchor([]).splitlines()
    assert lines[1].startswith("pass in quick on lo0")
    assert lines[2].startswith("pass in quick proto tcp from { 192.168.65.0/24 }")
    assert lines[3].startswith("block")


def test_the_container_network_is_listed_once():
    rules = macos_box.render_pf_anchor(["192.168.65.0/24", "10.1.0.0/16"])
    assert rules.count("192.168.65.0/24") == 1


@pytest.mark.parametrize("bad", ["", " 10.0.0.1", "10.0.0.1; rm -rf /", "any",
                                 "10.0.0.0/33", "$(id)", "10.0.0.1 }", None, 5])
def test_anything_but_a_literal_address_or_network_is_rejected(bad):
    with pytest.raises(ValueError):
        macos_box.render_pf_anchor([bad])


@pytest.mark.parametrize("ports", [[], [0], [70000]])
def test_a_bad_port_list_is_rejected(ports):
    with pytest.raises(ValueError):
        macos_box.render_pf_anchor([], ports=ports)


def test_the_remote_command_quotes_the_ruleset_and_loads_the_anchor():
    rules = macos_box.render_pf_anchor(LAN)
    command = macos_box.pf_apply_command(rules)
    words = shlex.split(command.split("|")[0])
    assert words == ["printf", "%s", rules]
    assert f"-a {macos_box.PF_ANCHOR} -f {macos_box.PF_ANCHOR_FILE}" in command
    # Under com.apple/, which the stock pf.conf already evaluates.
    assert macos_box.PF_ANCHOR.startswith("com.apple/")


def test_applying_runs_one_ssh_command_with_a_terminal_for_sudo():
    run = mock.Mock(return_value=SimpleNamespace(returncode=0))
    assert _remote_macos.apply_mac_firewall("me@h", ["-i", "k"], LAN, run=run) is True
    argv = run.call_args.args[0]
    assert argv[:4] == ["ssh", "-i", "k", "-t"] and argv[4] == "me@h"
    assert argv[5] == macos_box.pf_apply_command(macos_box.render_pf_anchor(LAN))


def test_applying_with_no_list_loads_the_anchor_file_already_there():
    run = mock.Mock(return_value=SimpleNamespace(returncode=0))
    assert _remote_macos.apply_mac_firewall("me@h", [], run=run) is True
    assert run.call_args.args[0][-1] == macos_box.pf_apply_command(None)


def test_a_failed_apply_warns_and_does_not_abort(capsys):
    run = mock.Mock(return_value=SimpleNamespace(returncode=1))
    assert _remote_macos.apply_mac_firewall("me@h", [], run=run) is False
    assert "reachable from any machine" in capsys.readouterr().out


def _install(**flags):
    with mock.patch.object(_remote_macos, "mac_sudo_needs_a_terminal", return_value=False), \
            mock.patch.object(_remote_macos, "ship_installer"), \
            mock.patch.object(_remote_macos, "apply_mac_firewall") as apply, \
            mock.patch.object(macos_box, "running_from_checkout", return_value=None), \
            mock.patch.object(_remote_macos, "add_box"), \
            mock.patch.object(_remote_macos, "run_remote",
                              return_value={"ok": True, "box_version": "2.0.0",
                                            "python_port": 8301}):
        _remote_macos.install_remote_macos(
            mock.Mock(params={}), ssh_host="me@h", ip="10.0.0.5", user="me", box="mac",
            identity_args=[], version="v2.0.0", yes=True, **flags)
    return apply


def test_by_default_no_firewall_is_applied_and_the_warning_names_the_option(capsys):
    apply = _install()
    apply.assert_not_called()
    out = capsys.readouterr().out
    assert "with no firewall in front of them" in out
    assert "--firewall-allow" in out


def test_firewall_allow_applies_the_anchor_with_those_networks(capsys):
    apply = _install(firewall_allow=("10.1.0.0/16",))
    apply.assert_called_once_with("me@h", [], ["10.1.0.0/16"])
    out = capsys.readouterr().out
    assert "with no firewall" not in out
    assert "10.1.0.0/16" in out


# ------------------------------------------------- the apply command, run
#
# The remote commands run here in /bin/sh with sudo, pfctl, tee, chown, chmod,
# launchctl and rm replaced by stubs that log their arguments, so the exit
# status and the order of the steps are what a Mac would see.

_STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0")" in
  sudo) exec "$@" ;;
  tee) cat > "$STUB_DIR/$(basename "$1")" ;;
  pfctl)
    case " $* " in
      *" -sr "*) cat "$STUB_DIR/main-ruleset" ;;
      *" -f "*) exit "${PF_LOAD_STATUS:-0}" ;;
    esac ;;
esac
exit 0
"""


@pytest.fixture
def mac_shell(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sudo", "tee", "pfctl", "chown", "chmod", "launchctl", "rm"):
        (bin_dir / name).write_text(_STUB)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "main-ruleset").write_text(
        'scrub-anchor "com.apple/*" all fragment reassemble\n'
        'anchor "com.apple/*" all\n')

    def run(command, **env):
        import subprocess
        log = tmp_path / "log"
        log.write_text("")
        done = subprocess.run(
            ["/bin/sh", "-c", command], capture_output=True, text=True, timeout=30, check=False,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "STUB_LOG": str(log),
                 "STUB_DIR": str(tmp_path), **env})
        return done.returncode, log.read_text().splitlines()
    run.dir = tmp_path
    return run


def _apply():
    return macos_box.pf_apply_command(macos_box.render_pf_anchor(LAN))


def test_applying_loads_the_rules_enables_pf_then_persists_them(mac_shell):
    status, log = mac_shell(_apply())
    assert status == 0
    steps = [line for line in log if line.startswith(("pfctl", "tee"))]
    assert steps[0] == f"tee {macos_box.PF_ANCHOR_FILE}"
    assert steps[1] == f"pfctl -q -a {macos_box.PF_ANCHOR} -f {macos_box.PF_ANCHOR_FILE}"
    assert steps[2] == "pfctl -q -E"
    assert steps[3] == f"tee {macos_box.PF_BOOT_PLIST}"
    assert steps[4] == "pfctl -sr"
    written = (mac_shell.dir / "com.lagerdata.box").read_text()
    assert written == macos_box.render_pf_anchor(LAN)
    boot = plistlib.loads((mac_shell.dir / f"{macos_box.PF_BOOT_LABEL}.plist").read_bytes())
    assert boot["Label"] == macos_box.PF_BOOT_LABEL and boot["RunAtLoad"] is True


def test_reloading_keeps_the_anchor_file_and_still_persists_it(mac_shell):
    status, log = mac_shell(macos_box.pf_apply_command(None))
    assert status == 0
    steps = [line for line in log if line.startswith(("pfctl", "tee"))]
    assert steps == [f"pfctl -q -a {macos_box.PF_ANCHOR} -f {macos_box.PF_ANCHOR_FILE}",
                     "pfctl -q -E", f"tee {macos_box.PF_BOOT_PLIST}", "pfctl -sr"]
    assert not (mac_shell.dir / "com.lagerdata.box").exists()


def test_rules_that_do_not_load_are_never_persisted_or_enabled(mac_shell):
    status, log = mac_shell(_apply(), PF_LOAD_STATUS="1")
    assert status not in (0, macos_box.PF_NOT_REFERENCED_STATUS)
    assert not (mac_shell.dir / f"{macos_box.PF_BOOT_LABEL}.plist").exists()
    assert "pfctl -q -E" not in log


def test_a_pf_conf_without_the_com_apple_anchor_is_reported(mac_shell):
    # A hand-written /etc/pf.conf that drops `anchor "com.apple/*"` never
    # evaluates the Box's rules, even though they loaded.
    (mac_shell.dir / "main-ruleset").write_text("pass all\n")
    status, _log = mac_shell(_apply())
    assert status == macos_box.PF_NOT_REFERENCED_STATUS


def test_the_boot_job_waits_for_pf_conf_then_loads_the_anchor_and_enables_pf(mac_shell):
    script = macos_box.pf_boot_plist()
    argv = plistlib.loads(script)["ProgramArguments"]
    assert argv[:2] == ["/bin/sh", "-c"]
    # The stubs stand in for /sbin/pfctl and /usr/bin/grep.
    command = macos_box.pf_boot_script(wait_s=2).replace("/sbin/pfctl", "pfctl") \
        .replace("/usr/bin/grep", "grep")
    assert argv[2] == macos_box.pf_boot_script()
    status, log = mac_shell(command)
    assert status == 0
    assert log == ["pfctl -sr",
                   f"pfctl -q -a {macos_box.PF_ANCHOR} -f {macos_box.PF_ANCHOR_FILE}",
                   "pfctl -q -E"]


def test_removing_does_nothing_and_asks_no_password_when_nothing_is_installed(mac_shell):
    status, log = mac_shell(macos_box.pf_remove_command())
    assert status == 0 and log == []


def test_removing_flushes_the_anchor_and_deletes_the_file_and_boot_job():
    command = macos_box.pf_remove_command()
    assert f"sudo launchctl bootout system/{macos_box.PF_BOOT_LABEL}" in command
    assert f"sudo pfctl -q -a {macos_box.PF_ANCHOR} -F all" in command
    assert f"sudo rm -f {macos_box.PF_ANCHOR_FILE} {macos_box.PF_BOOT_PLIST}" in command
    assert command.startswith(f"if [ -e {macos_box.PF_ANCHOR_FILE} ] || "
                              f"[ -e {macos_box.PF_BOOT_PLIST} ]; then ")


# ----------------------------------------------- what the CLI says and does

def test_the_ports_are_called_limited_only_after_the_rules_applied(capsys):
    said_before = []
    run = mock.Mock(side_effect=lambda *a, **k: said_before.append(capsys.readouterr().out)
                    or SimpleNamespace(returncode=0))
    assert _remote_macos.apply_mac_firewall("me@h", [], LAN, run=run) is True
    assert "are limited" not in said_before[0]
    after = capsys.readouterr().out
    assert "are limited by a pf firewall anchor" in after
    assert "10.1.0.0/16, fd00::/8" in after and "Tailscale" not in after
    assert "every boot" in after


# 10: loaded, but pf.conf does not evaluate com.apple/* (PF_NOT_REFERENCED_STATUS).
@pytest.mark.parametrize("status", [1, 255, 10])
def test_no_protection_is_claimed_when_the_rules_do_not_apply(capsys, status):
    run = mock.Mock(return_value=SimpleNamespace(returncode=status))
    assert _remote_macos.apply_mac_firewall("me@h", [], LAN, run=run) is False
    out = capsys.readouterr().out
    assert "are limited" not in out
    assert "reachable from any machine" in out
    if status == 10:
        assert 'anchor "com.apple/*"' in out


def test_the_install_announces_the_firewall_but_claims_nothing_before_it_loads(capsys):
    _install(firewall_allow=("10.1.0.0/16",))
    assert "are limited" not in capsys.readouterr().out


@pytest.mark.parametrize("status,expected", [(0, True), (1, False), (255, None)])
def test_whether_a_mac_has_the_anchor(status, expected):
    run = mock.Mock(return_value=SimpleNamespace(returncode=status))
    assert _remote_macos.mac_firewall_installed("me@h", [], run=run) is expected
    assert run.call_args.args[0][-1] == f"test -e {macos_box.PF_ANCHOR_FILE}"


def test_a_mac_that_cannot_be_asked_about_the_anchor_is_unknown():
    run = mock.Mock(side_effect=OSError("no ssh"))
    assert _remote_macos.mac_firewall_installed("me@h", [], run=run) is None


def _update(installed, **flags):
    with mock.patch.object(_remote_macos, "_connect", return_value=("me@h", [])), \
            mock.patch.object(_remote_macos, "mac_firewall_installed",
                              return_value=installed) as asked, \
            mock.patch.object(_remote_macos, "mac_sudo_needs_a_terminal", return_value=False), \
            mock.patch.object(_remote_macos, "ship_installer"), \
            mock.patch.object(_remote_macos, "apply_mac_firewall") as apply, \
            mock.patch.object(macos_box, "running_from_checkout", return_value=None), \
            mock.patch.object(_remote_macos, "add_box"), \
            mock.patch.object(_remote_macos, "run_remote",
                              return_value={"ok": True, "box_version": "2.0.0"}):
        _remote_macos.update_remote_macos(mock.Mock(params={}), ip="h", user="me",
                                          version="v2.0.0", yes=True, **flags)
    return asked, apply


def test_an_update_never_adds_the_firewall_to_a_mac_without_it(capsys):
    # Machines on that Mac's LAN reach the Box today; an update must not
    # cut them off.
    _asked, apply = _update(False)
    apply.assert_not_called()
    out = capsys.readouterr().out
    assert "with no firewall in front of them" in out
    assert "--firewall-allow" in out


def test_an_update_reloads_the_firewall_of_a_mac_that_has_it(capsys):
    # The anchor file on the Mac keeps the networks the install allowed.
    _asked, apply = _update(True)
    apply.assert_called_once_with("me@h", [])
    assert "loaded again" in capsys.readouterr().out


def test_an_update_that_cannot_check_leaves_the_firewall_alone(capsys):
    _asked, apply = _update(None)
    apply.assert_not_called()
    out = capsys.readouterr().out
    assert "cannot check that Mac for a pf firewall anchor" in out
    assert "no firewall in front of them" not in out


@pytest.mark.parametrize("installed", [False, True, None])
def test_update_firewall_allow_writes_that_list_without_asking(installed):
    asked, apply = _update(installed, firewall_allow=("10.2.0.0/16",))
    asked.assert_not_called()
    apply.assert_called_once_with("me@h", [], ["10.2.0.0/16"])


def _cli(module_name):
    import importlib
    return importlib.import_module(f"cli.commands.utility.{module_name}")


@pytest.mark.parametrize("command", ["install", "update"])
@pytest.mark.parametrize("bad", ["10.0.0.0/33", "lan", "10.0.0.1; id", " 10.0.0.0/8", ""])
def test_a_bad_cidr_is_a_usage_error(command, bad, tmp_path, monkeypatch):
    from click.testing import CliRunner
    monkeypatch.setenv("LAGER_CONFIG_FILE_DIR", str(tmp_path))
    module = _cli(command)
    with mock.patch("subprocess.run") as ran:
        result = CliRunner().invoke(getattr(module, command),
                                    ["--ip" if command == "install" else "--box", "10.0.0.6",
                                     "--yes", "--firewall-allow", bad], obj={})
    assert result.exit_code == 2, result.output
    assert "CIDR" in result.output
    ran.assert_not_called()


def test_cidrs_are_normalised_and_repeatable():
    from cli.core.param_types import NetworkParamType
    kind = NetworkParamType()
    assert kind.convert("10.1.2.3/16", None, None) == "10.1.0.0/16"
    assert kind.convert("10.1.2.3", None, None) == "10.1.2.3/32"
    assert kind.convert("FD00::1/8", None, None) == "fd00::/8"


def test_install_refuses_skip_firewall_with_firewall_allow(tmp_path, monkeypatch):
    from click.testing import CliRunner
    monkeypatch.setenv("LAGER_CONFIG_FILE_DIR", str(tmp_path))
    install = _cli("install")
    with mock.patch("subprocess.run") as ran:
        result = CliRunner().invoke(install.install,
                                    ["--ip", "10.0.0.6", "--yes", "--skip-firewall",
                                     "--firewall-allow", "10.1.0.0/16"], obj={})
    assert result.exit_code == 2, result.output
    assert "mutually exclusive" in result.output
    ran.assert_not_called()


def _install_cli(is_mac, *args):
    from click.testing import CliRunner
    install = _cli("install")
    with mock.patch.object(install, "probe_box_identity",
                           return_value=("key", SimpleNamespace(returncode=0, stderr=""))), \
            mock.patch.object(_remote_macos, "remote_is_macos", return_value=is_mac), \
            mock.patch.object(_remote_macos, "install_remote_macos") as handed, \
            mock.patch.object(install, "box_sudo_needs_a_terminal") as linux_step:
        result = CliRunner().invoke(install.install,
                                    ["--ip", "10.0.0.6", "--user", "me", "--yes", *args],
                                    obj={})
    return result, handed, linux_step


def test_install_hands_firewall_allow_to_a_remote_mac(tmp_path, monkeypatch):
    monkeypatch.setenv("LAGER_CONFIG_FILE_DIR", str(tmp_path))
    result, handed, _linux = _install_cli(True, "--firewall-allow", "10.1.2.3/16",
                                          "--firewall-allow", "fd00::/8")
    assert result.exit_code == 0, result.output
    assert handed.call_args.kwargs["firewall_allow"] == ("10.1.0.0/16", "fd00::/8")
    assert "Ignoring --firewall-allow" not in result.output


def test_install_refuses_firewall_allow_for_a_linux_box(tmp_path, monkeypatch):
    monkeypatch.setenv("LAGER_CONFIG_FILE_DIR", str(tmp_path))
    result, handed, linux_step = _install_cli(False, "--firewall-allow", "10.1.0.0/16")
    assert result.exit_code == 2, result.output
    assert "--firewall-allow applies only to a Box on a remote Mac" in result.output
    assert "--corporate-vpn" in result.output
    handed.assert_not_called()
    linux_step.assert_not_called()


def test_lager_update_passes_firewall_allow_only_for_a_remote_mac(tmp_path, monkeypatch):
    import importlib

    from click.testing import CliRunner

    from cli import box_storage
    update_module = importlib.import_module("cli.commands.utility.update")
    monkeypatch.setenv("LAGER_CONFIG_FILE_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    box_storage.add_box("mac", "10.0.0.6", user="me", python_port=8301, platform="macos")
    box_storage.add_box("linux", "10.0.0.5", user="lagerdata", version="1.0.0")
    for args, expected in ((["--box", "mac", "--yes"], ()),
                           (["--box", "mac", "--yes", "--firewall-allow", "10.1.0.0/16",
                             "--firewall-allow", "100.64.0.0/10"],
                            ("10.1.0.0/16", "100.64.0.0/10"))):
        with mock.patch.object(_remote_macos, "update_remote_macos") as updated:
            result = CliRunner().invoke(update_module.update, args, obj={})
        assert result.exit_code == 0, result.output
        assert updated.call_args.kwargs["firewall_allow"] == expected
    with mock.patch("subprocess.run") as ran:
        result = CliRunner().invoke(update_module.update,
                                    ["--box", "linux", "--yes", "--firewall-allow",
                                     "10.1.0.0/16"], obj={})
    assert result.exit_code == 2, result.output
    assert "--firewall-allow applies only to a Box saved as a remote Mac" in result.output
    assert "--corporate-vpn" in result.output
    ran.assert_not_called()


def test_uninstall_removes_the_firewall_after_the_box():
    order = []
    with mock.patch.object(_remote_macos, "_connect", return_value=("me@h", [])), \
            mock.patch.object(_remote_macos, "ship_installer"), \
            mock.patch.object(_remote_macos, "run_remote",
                              side_effect=lambda *a: order.append("box") or {"ok": True}), \
            mock.patch.object(_remote_macos, "remove_mac_firewall",
                              side_effect=lambda *a: order.append("firewall")), \
            mock.patch.object(_remote_macos, "get_box_name_by_ip", return_value=None):
        _remote_macos.uninstall_remote_macos(mock.Mock(), ip="h", user="me",
                                             purge_config=False, yes=True, dry_run=False)
    assert order == ["box", "firewall"]


def test_removing_runs_with_a_terminal_and_warns_on_failure(capsys):
    run = mock.Mock(return_value=SimpleNamespace(returncode=1))
    assert _remote_macos.remove_mac_firewall("me@h", ["-i", "k"], run=run) is False
    argv = run.call_args.args[0]
    assert argv[:4] == ["ssh", "-i", "k", "-t"]
    assert argv[-1] == macos_box.pf_remove_command()
    assert "was not removed" in capsys.readouterr().out
