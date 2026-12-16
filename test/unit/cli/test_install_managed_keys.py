# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager install` on a box whose SSH keys a control plane manages.

The deploy script appended the lager_box key to authorized_keys and then tried
to register it in the control plane's key directory, which warned on every
install: "Could not register the SSH key ... will not survive a rebuild". The
key itself was a credential the control plane never granted -- its next sweep
removed it and the next install put it back. `lager update` already asks the
box whether a control plane manages it and installs no key there; install now
asks the same question and tells the script, which then adds and registers
nothing and connects with the key that reached the box.
"""

import importlib
import os
import pathlib
import subprocess
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[3]
DEPLOY_SCRIPT = ROOT / "cli" / "deployment" / "scripts" / "setup_and_deploy_box.sh"
INSTALL_PY = ROOT / "cli" / "commands" / "utility" / "install.py"

install_mod = importlib.import_module("cli.commands.utility.install")


class TestTheEnvironment:
    def test_a_managed_box_is_named_with_the_identity(self):
        env = install_mod._deploy_env("lagerdata", keys_managed=True,
                                      identity="/home/me/.ssh/lager_box")
        assert env["LAGER_BOX_KEYS_MANAGED"] == "1"
        assert env["LAGER_SSH_IDENTITY"] == "/home/me/.ssh/lager_box"

    def test_ssh_defaults_are_an_empty_identity(self):
        env = install_mod._deploy_env("lagerdata", keys_managed=True, identity=None)
        assert env["LAGER_SSH_IDENTITY"] == ""

    def test_an_unmanaged_box_sets_nothing_and_inherits_nothing(self):
        stale = {"LAGER_BOX_KEYS_MANAGED": "1", "LAGER_SSH_IDENTITY": "/tmp/x"}
        with mock.patch.dict(os.environ, stale):
            env = install_mod._deploy_env("lagerdata")
        assert "LAGER_BOX_KEYS_MANAGED" not in env
        assert "LAGER_SSH_IDENTITY" not in env

    def test_install_asks_the_box_and_both_runs_use_the_answer(self):
        source = INSTALL_PY.read_text()
        assert "keys_managed=box_has_control_plane(ssh_host), identity=identity" in source
        assert source.count("env=deploy_env,") == 2
        assert "env=_deploy_env(" not in source


def _key_step():
    """The script's key check, from the managed flag to the end of its if."""
    script = DEPLOY_SCRIPT.read_text()
    start = script.index('BOX_KEYS_MANAGED="${LAGER_BOX_KEYS_MANAGED:-}"')
    check = script.index('print_info "Testing existing SSH configuration..."', start)
    end = script.index("\nfi\n", check) + len("\nfi\n")
    return script[start:end]


def _run_key_step(tmp_path, env_extra, ssh_rc=1):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "ssh-calls"
    ssh = bin_dir / "ssh"
    ssh.write_text(f'#!/bin/bash\necho "$*" >> {calls}\nexit {ssh_rc}\n')
    ssh.chmod(0o755)
    harness = tmp_path / "step.sh"
    harness.write_text(
        "print_info() { echo \"[INFO] $1\"; }\n"
        "print_success() { echo \"[OK] $1\"; }\n"
        "KEY_FILE=/home/me/.ssh/lager_box\nKEY_BLOB=AAAAkey\n"
        "IDENTITY_OPT=\"\"\nNEEDS_SSH_SETUP=false\nBOX_USER=lagerdata\nBOX_IP=10.0.0.5\n"
        + _key_step()
        + 'echo "IDENTITY_OPT=[$IDENTITY_OPT] NEEDS_SSH_SETUP=$NEEDS_SSH_SETUP"\n'
    )
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", **env_extra}
    out = subprocess.run(["bash", str(harness)], capture_output=True, text=True, env=env).stdout
    return out, calls.read_text() if calls.exists() else ""


class TestTheKeyStep:
    def test_a_managed_box_gets_no_key_and_uses_the_one_that_reached_it(self, tmp_path):
        out, calls = _run_key_step(tmp_path, {
            "LAGER_BOX_KEYS_MANAGED": "1", "LAGER_SSH_IDENTITY": "/home/me/.ssh/other"})
        assert "IDENTITY_OPT=[-i /home/me/.ssh/other] NEEDS_SSH_SETUP=false" in out
        assert "managed by a control plane" in out
        assert calls == ""  # not even asked whether lager_box is there

    def test_a_managed_box_reached_on_ssh_defaults_names_no_identity(self, tmp_path):
        out, _ = _run_key_step(tmp_path, {
            "LAGER_BOX_KEYS_MANAGED": "1", "LAGER_SSH_IDENTITY": ""})
        assert "IDENTITY_OPT=[] NEEDS_SSH_SETUP=false" in out

    def test_an_unmanaged_box_without_the_key_still_sets_it_up(self, tmp_path):
        out, calls = _run_key_step(tmp_path, {}, ssh_rc=1)
        assert "NEEDS_SSH_SETUP=true" in out
        assert "grep -qF" in calls

    def test_an_unmanaged_box_with_the_key_uses_it(self, tmp_path):
        out, _ = _run_key_step(tmp_path, {}, ssh_rc=0)
        assert "IDENTITY_OPT=[-i /home/me/.ssh/lager_box] NEEDS_SSH_SETUP=false" in out

    def test_a_managed_box_registers_nothing(self):
        script = DEPLOY_SCRIPT.read_text()
        reg = script.index('KEY_REG_NAME="lager-box-')
        guard = script.rindex("\nif ", 0, reg)
        assert script[guard:reg].startswith('\nif [ "$BOX_KEYS_MANAGED" != "1" ] && [ -f "$KEY_FILE.pub" ]; then')


class TestTheOutput:
    def test_the_fixed_header_lines_are_verbose_only(self):
        source = INSTALL_PY.read_text()
        mode = source.index("Mode: Git sparse checkout")
        assert source.rindex("if verbose:", 0, mode) > source.rindex("\n    click.echo(f\"  User:", 0, mode)

    def test_a_saved_box_on_a_release_ends_on_the_closing_line(self):
        source = INSTALL_PY.read_text()
        assert "if box is not None and is_release and not fork:\n        return" in source

    def test_the_log_path_is_shown_only_after_a_warning(self):
        source = INSTALL_PY.read_text()
        assert "if quiet and deploy_view is not None and deploy_view.warnings:" in source
