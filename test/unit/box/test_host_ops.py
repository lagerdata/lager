# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for cli/commands/box/_host_ops.py.

Drives every branch of apt_install + sysctl_apply via injected SshRunners.
Mirrors test_mount_prep's style: no real SSH, no real subprocess.
"""

import unittest

from cli.commands.box import _host_ops as ops


def _runner_returning(rc, stdout="", stderr=""):
    calls = []

    def runner(box_ip, cmd, *, stdin=None):
        calls.append((box_ip, cmd, stdin))
        return rc, stdout, stderr

    return runner, calls


class AptInstall(unittest.TestCase):
    def test_no_packages_is_noop(self):
        runner, calls = _runner_returning(0)
        result = ops.apt_install("1.2.3.4", [], ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "noop")
        self.assertEqual(calls, [])

    def test_happy_path_runs_apt_get(self):
        runner, calls = _runner_returning(0)
        result = ops.apt_install("1.2.3.4", ["tcpdump", "iptables-persistent"], ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "installed")
        self.assertEqual(len(calls), 1)
        _, cmd, _ = calls[0]
        self.assertIn("apt-get install -y", cmd)
        self.assertIn("tcpdump", cmd)
        self.assertIn("iptables-persistent", cmd)
        self.assertIn("DEBIAN_FRONTEND=noninteractive", cmd)
        # needrestart is an apt post-invoke hook: unsuppressed it can raise a
        # full-screen "Pending kernel upgrade" dialog that blocks the install
        # waiting on a keypress, and in mode=a it restarts services on its own
        # -- including docker, which would spend a start against
        # docker.service's StartLimitBurst.
        self.assertIn("NEEDRESTART_SUSPEND=1", cmd)
        self.assertIn("--no-install-recommends", cmd)

    def test_sudo_failure_surfaces_bootstrap_message(self):
        runner, _ = _runner_returning(
            1, stderr="sudo: a password is required",
        )
        result = ops.apt_install("1.2.3.4", ["tcpdump"], ssh_runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.action, "failed")
        self.assertIn("passwordless sudo is not configured", result.message)
        self.assertIn("/etc/sudoers.d/lager-box-config", result.message)
        self.assertIsNotNone(result.manual_fix)
        self.assertIn("sudo apt-get install", result.manual_fix)

    def test_apt_real_failure_does_not_show_bootstrap(self):
        runner, _ = _runner_returning(
            100, stderr="E: Unable to locate package fake-package",
        )
        result = ops.apt_install("1.2.3.4", ["fake-package"], ssh_runner=runner)
        self.assertFalse(result.ok)
        self.assertIn("Unable to locate package", result.message)
        # Bootstrap noise would only confuse users when the real problem is
        # a typo'd package name.
        self.assertNotIn("/etc/sudoers.d/lager-box-config", result.message)

    def test_packages_are_shell_quoted(self):
        # Even though the validator rejects shell metacharacters, defense-in-
        # depth: anything that reaches apt_install gets quoted.
        runner, calls = _runner_returning(0)
        ops.apt_install("1.2.3.4", ["weird name"], ssh_runner=runner)
        _, cmd, _ = calls[0]
        self.assertIn("'weird name'", cmd)


class SysctlApply(unittest.TestCase):
    def test_empty_clears_conf(self):
        runner, calls = _runner_returning(0)
        result = ops.sysctl_apply("1.2.3.4", {}, ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "cleared")
        self.assertEqual(len(calls), 1)
        _, cmd, _ = calls[0]
        self.assertIn("rm -f", cmd)
        self.assertIn("99-lager-box-config.conf", cmd)
        self.assertIn("sysctl --system", cmd)

    def test_writes_keys_in_sorted_order(self):
        captured = []

        def runner(box_ip, cmd, *, stdin=None):
            captured.append((cmd, stdin))
            return 0, "", ""

        result = ops.sysctl_apply(
            "1.2.3.4",
            {"net.ipv4.ip_forward": "1", "kernel.shmmax": "68719476736"},
            ssh_runner=runner,
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(captured), 1)
        cmd, body = captured[0]
        self.assertIsNotNone(body)
        # Sorted by key: kernel.* then net.*
        self.assertLess(
            body.index("kernel.shmmax"),
            body.index("net.ipv4.ip_forward"),
        )
        self.assertIn("kernel.shmmax = 68719476736", body)
        self.assertIn("net.ipv4.ip_forward = 1", body)
        self.assertIn("tee", cmd)
        self.assertIn("sysctl --system", cmd)

    def test_sudo_failure_returns_bootstrap(self):
        def runner(box_ip, cmd, *, stdin=None):
            return 1, "", "sudo: a password is required"

        result = ops.sysctl_apply(
            "1.2.3.4", {"net.ipv4.ip_forward": "1"}, ssh_runner=runner,
        )
        self.assertFalse(result.ok)
        self.assertIn("passwordless sudo is not configured", result.message)
        self.assertIn("/etc/sudoers.d/lager-box-config", result.message)
        self.assertIsNotNone(result.manual_fix)


class RenderUdevRulesFile(unittest.TestCase):
    def test_permission_only(self):
        body = ops.render_udev_rules_file([{"vid": "1209", "pid": "0001", "mode": "0666"}])
        self.assertIn("# Managed by `lager box-config udev`", body)
        self.assertIn('ATTRS{idVendor}=="1209"', body)
        self.assertIn('ATTRS{idProduct}=="0001"', body)
        self.assertIn('MODE="0666"', body)  # explicit mode override is honored
        self.assertIn('GROUP="lager"', body)
        self.assertNotIn("usbtmc/unbind", body)

    def test_default_mode_is_group_scoped(self):
        body = ops.render_udev_rules_file([{"vid": "1209", "pid": "0001"}])
        self.assertIn('MODE="0660"', body)
        self.assertIn('GROUP="lager"', body)

    def test_usbtmc_emits_unbind(self):
        body = ops.render_udev_rules_file(
            [{"vid": "1ab1", "pid": "0e11", "mode": "0660", "usbtmc": True}]
        )
        self.assertIn('MODE="0660"', body)
        self.assertIn("usbtmc/unbind", body)
        self.assertIn('DRIVER=="usbtmc"', body)

    def test_block_grants_the_sticks_disk_node(self):
        body = ops.render_udev_rules_file(
            [{"vid": "0781", "pid": "5567", "mode": "0660", "block": True}]
        )
        self.assertIn('SUBSYSTEM=="block", ATTRS{idVendor}=="0781", '
                      'ATTRS{idProduct}=="5567", MODE="0660", GROUP="lager"', body)

    def test_no_block_line_unless_asked(self):
        body = ops.render_udev_rules_file([{"vid": "0781", "pid": "5567"}])
        self.assertNotIn('SUBSYSTEM=="block"', body)

    def test_the_two_renderers_write_the_same_rules(self):
        from lager.box_config import config as cfg
        for rule in ({"vid": "0781", "pid": "5567", "mode": "0660", "block": True},
                     {"vid": "1ab1", "pid": "0e11", "mode": "0660", "usbtmc": True},
                     {"vid": "1209", "pid": "0001", "mode": "0660"}):
            body = ops.render_udev_rules_file([rule])
            box_lines = cfg.UdevRule(**rule).to_rule_lines()
            rule_lines = [l for l in body.splitlines() if l and not l.startswith("# Managed")]
            self.assertEqual(rule_lines, box_lines)

    def test_empty_is_header_only(self):
        body = ops.render_udev_rules_file([])
        self.assertEqual(body.strip(), "# Managed by `lager box-config udev`; manual edits are overwritten on apply.")


class UdevApply(unittest.TestCase):
    def test_happy_path_installs_and_reloads(self):
        runner, calls = _runner_returning(0)
        result = ops.udev_apply(
            "1.2.3.4", [{"vid": "1209", "pid": "0001", "mode": "0666"}], ssh_runner=runner,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "applied")
        self.assertEqual(len(calls), 1)
        _, cmd, stdin = calls[0]
        # File body is piped via stdin to tee — never interpolated into the cmd.
        self.assertIn("tee /tmp/99-lager-user.rules", cmd)
        self.assertIn('MODE="0666"', stdin)
        # cp/chmod/udevadm shapes must match the lagerdata-udev NOPASSWD specs:
        # absolute binary paths, cp into the directory (the glob's dest).
        self.assertIn("sudo -n /bin/cp /tmp/99-lager-user.rules /etc/udev/rules.d/", cmd)
        self.assertIn("sudo -n /bin/chmod 644 /etc/udev/rules.d/99-lager-user.rules", cmd)
        self.assertIn("sudo -n /usr/bin/udevadm control --reload-rules", cmd)
        self.assertIn("sudo -n /usr/bin/udevadm trigger", cmd)

    def test_empty_clears(self):
        runner, calls = _runner_returning(0)
        result = ops.udev_apply("1.2.3.4", [], ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "cleared")
        # Still cp's a (header-only) file — no `rm` permission is needed.
        _, cmd, _ = calls[0]
        self.assertIn("/bin/cp", cmd)

    def test_sudo_failure_returns_bootstrap(self):
        def runner(box_ip, cmd, *, stdin=None):
            return 1, "", "sudo: a password is required"

        result = ops.udev_apply(
            "1.2.3.4", [{"vid": "1209", "pid": "0001"}], ssh_runner=runner,
        )
        self.assertFalse(result.ok)
        self.assertIn("passwordless sudo is not configured", result.message)
        self.assertIn("/etc/sudoers.d/lagerdata-udev", result.message)
        self.assertIsNotNone(result.manual_fix)


class BoxcfgSudoers(unittest.TestCase):
    # For the default user, the GRANTS must stay byte-identical to what
    # `lager install`/`lager update` shipped before the rule content was
    # centralized here (v0.31.2) — re-running against an already-provisioned
    # lagerdata box must not change what the box user is allowed to do.
    #
    # The generated command is no longer byte-identical to that era: the
    # ownership banner was added ahead of the rules. That is deliberate and
    # touches no grant — which is exactly what the split below pins. If this
    # test fails because a rule line moved, that is a real permission change
    # and needs the same scrutiny as any other.
    LEGACY_RULES = [
        "lagerdata ALL=(root) NOPASSWD: SETENV: /usr/bin/apt-get",
        "lagerdata ALL=(root) NOPASSWD: /bin/mkdir, /bin/chown, "
        "/usr/sbin/sysctl --system, /sbin/sysctl --system, "
        "/usr/bin/tee /etc/sysctl.d/99-lager-box-config.conf, "
        "/bin/rm -f /etc/sysctl.d/99-lager-box-config.conf, "
        "/bin/cp /etc/lager/box_config.applied.json /etc/lager/box_config.json",
    ]

    def test_default_user_grants_match_legacy(self):
        self.assertEqual(ops.boxcfg_sudoers_rules(), self.LEGACY_RULES)

    def test_bootstrap_cmd_writes_banner_then_legacy_grants(self):
        cmd = ops.boxcfg_sudoers_bootstrap_cmd()
        expected_lines = ops.BOXCFG_SUDOERS_BANNER + self.LEGACY_RULES
        quoted = " ".join(f"'{line}'" for line in expected_lines)
        self.assertEqual(
            cmd,
            f"printf '%s\\n' {quoted} "
            "| sudo tee /etc/sudoers.d/lager-box-config >/dev/null "
            "&& sudo chmod 440 /etc/sudoers.d/lager-box-config "
            f"&& sudo touch {ops.BOXCFG_SUDOERS_MARKER} "
            f"&& sudo chmod 644 {ops.BOXCFG_SUDOERS_MARKER}",
        )

    def test_marker_stays_v2_so_existing_boxes_are_not_rewritten(self):
        # Deliberate: the probe skips the bootstrap while the marker is
        # present, so keeping v2 means already-provisioned boxes are left
        # alone. The banner is comments only, and both generations grant
        # identical commands, so a box on either one is correct. Bumping to
        # deliver comments would charge every box an interactive sudo prompt
        # (`sudo tee` into /etc/sudoers.d/ has no NOPASSWD grant) and would
        # fail outright on tty-less automated updates.
        #
        # Bump for a rule-line change, not for a comment.
        self.assertEqual(ops.BOXCFG_SUDOERS_MARKER, "/etc/lager/.boxcfg-sudoers-v2")

    def test_rules_name_the_given_user(self):
        # The whole point of parameterizing: on a box whose login user isn't
        # `lagerdata`, the rule must grant that user, or `sudo -n apt-get`
        # never matches.
        rules = ops.boxcfg_sudoers_rules("benchtest")
        self.assertEqual(len(rules), 2)
        for rule in rules:
            self.assertTrue(rule.startswith("benchtest ALL=(root) NOPASSWD: "), rule)
        self.assertNotIn("lagerdata", " ".join(rules))

    def test_bootstrap_cmd_interpolates_user(self):
        cmd = ops.boxcfg_sudoers_bootstrap_cmd("benchtest")
        self.assertIn("'benchtest ALL=(root) NOPASSWD: SETENV: /usr/bin/apt-get'", cmd)
        self.assertNotIn("lagerdata", cmd)

    def test_rules_raise_on_invalid_user(self):
        # Backstop for executed sudoers content: install/update validate
        # before calling, so a raise here means a future caller forgot —
        # fail loudly instead of writing tainted root-owned sudoers.
        for user in ["", "a'b", "a\nb ALL=(ALL) NOPASSWD: ALL", "$(reboot)"]:
            with self.assertRaises(ValueError, msg=repr(user)):
                ops.boxcfg_sudoers_rules(user)

    def test_bootstrap_cmd_raises_on_invalid_user(self):
        with self.assertRaises(ValueError):
            ops.boxcfg_sudoers_bootstrap_cmd("a;b")


class UsernameValidation(unittest.TestCase):
    def test_accepts_valid_usernames(self):
        for user in ["lagerdata", "benchtest", "lab-2", "_svc", "a.b-c_d", "Host$"]:
            self.assertTrue(ops.is_valid_unix_username(user), user)

    def test_rejects_injection_and_junk(self):
        for user in [
            None,
            "",
            "bad user",                      # space splits sudoers fields
            "a'b",                           # would close the shell quote
            "a\nb ALL=(ALL) NOPASSWD: ALL",  # sudoers line injection
            "$(reboot)",
            "a;b",
            "-flag",
            "1starts-with-digit",
        ]:
            self.assertFalse(ops.is_valid_unix_username(user), repr(user))


class BootstrapTexts(unittest.TestCase):
    def test_sudoers_bootstrap_names_user(self):
        text = ops.sudoers_bootstrap("benchtest")
        self.assertIn("'benchtest ALL=(root) NOPASSWD: SETENV: /usr/bin/apt-get'", text)
        self.assertNotIn("lagerdata", text)

    def test_udev_bootstrap_names_user(self):
        text = ops.udev_sudoers_bootstrap("benchtest")
        # Granted by filename, not by glob: sudo-rs rejects a wildcard in a
        # command argument, and this text is a sudoers file an operator pastes
        # as root (#313). test_sudoers_contract.py pins that it still grants
        # exactly what udev_apply runs.
        self.assertIn(
            f"benchtest ALL=(ALL) NOPASSWD: /bin/cp {ops._UDEV_TMP_PATH} "
            f"{ops.UDEV_RULES_DIR}",
            text,
        )
        self.assertNotIn("*", text)
        # The sudoers *filename* is historical and stays lagerdata-udev
        # (matching what setup_and_deploy_box.sh writes); only the rule
        # lines must name the login user.
        self.assertIn("/etc/sudoers.d/lagerdata-udev", text)

    def test_bootstrap_texts_fall_back_on_invalid_user(self):
        # These render inside error messages, so they must never raise and
        # never interpolate an unvalidated (box-storage) username into a
        # paste-into-root-shell snippet: invalid names fall back to the
        # historical default.
        evil = "a\nb ALL=(ALL) NOPASSWD: ALL"
        for renderer in [ops.sudoers_bootstrap, ops.udev_sudoers_bootstrap]:
            text = renderer(evil)
            self.assertNotIn(evil, text, renderer.__name__)
            self.assertIn("lagerdata", text, renderer.__name__)

    def test_failure_messages_carry_user(self):
        runner, _ = _runner_returning(1, stderr="sudo: a password is required")
        result = ops.apt_install("1.2.3.4", ["tcpdump"], ssh_runner=runner, user="benchtest")
        self.assertIn("benchtest ALL=(root)", result.message)
        result = ops.sysctl_apply("1.2.3.4", {"vm.dirty_ratio": "10"}, ssh_runner=runner, user="benchtest")
        self.assertIn("benchtest ALL=(root)", result.message)
        result = ops.udev_apply(
            "1.2.3.4", [{"vid": "1209", "pid": "0001"}], ssh_runner=runner, user="benchtest"
        )
        self.assertIn("benchtest ALL=(ALL)", result.message)


if __name__ == "__main__":
    unittest.main()


def _scripted_runner(results):
    """A runner that answers each call with the next (rc, stdout, stderr)."""
    calls = []
    answers = list(results)

    def runner(box_ip, cmd, *, stdin=None):
        calls.append(cmd)
        return answers.pop(0) if answers else (0, "", "")

    return runner, calls


class HostPackages(unittest.TestCase):
    """BlueZ on the box host: `lager update` installs what the probe says is
    missing, never prompting, and hands back one manual line when it can't."""

    def test_the_list_carries_bluez_and_its_unit(self):
        self.assertEqual(ops.host_package_names(), ["bluez"])
        self.assertEqual(ops.host_service_names(), ["bluetooth"])

    def test_nothing_missing_touches_nothing(self):
        runner, calls = _scripted_runner([])
        result = ops.ensure_host_packages("1.2.3.4", [], [], ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "noop")
        self.assertEqual(calls, [])

    def test_a_missing_package_is_installed_then_its_unit_checked(self):
        runner, calls = _scripted_runner([(0, "", ""), (0, "", "")])
        result = ops.ensure_host_packages("1.2.3.4", ["bluez"], [], ssh_runner=runner)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "installed")
        self.assertEqual(len(calls), 2)
        self.assertIn("sudo -n DEBIAN_FRONTEND=noninteractive", calls[0])
        self.assertIn("apt-get install -y --no-install-recommends bluez", calls[0])
        self.assertEqual(
            calls[1],
            "systemctl is-enabled --quiet bluetooth || sudo -n systemctl enable --now bluetooth")

    def test_a_disabled_unit_alone_is_enabled_without_apt(self):
        runner, calls = _scripted_runner([(0, "", "")])
        result = ops.ensure_host_packages("1.2.3.4", [], ["bluetooth"], ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("apt-get", calls[0])

    def test_apt_without_the_grant_gives_the_one_line_fix(self):
        runner, calls = _scripted_runner([(1, "", "sudo: a password is required")])
        result = ops.ensure_host_packages("1.2.3.4", ["bluez"], [], ssh_runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            result.manual_fix,
            "sudo apt-get install -y bluez && sudo systemctl enable --now bluetooth")

    def test_an_enable_that_needs_a_password_gives_the_enable_line(self):
        runner, _ = _scripted_runner([(1, "", "sudo: a password is required")])
        result = ops.ensure_host_packages("1.2.3.4", [], ["bluetooth"], ssh_runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.manual_fix, "sudo systemctl enable --now bluetooth")

    def test_names_not_on_the_list_are_ignored(self):
        runner, calls = _scripted_runner([])
        result = ops.ensure_host_packages(
            "1.2.3.4", ["curl; rm -rf /"], ["ssh"], ssh_runner=runner)
        self.assertEqual(result.action, "noop")
        self.assertEqual(calls, [])


class CaCertificates(unittest.TestCase):
    """`lager update` upgrades the host's ca-certificates on every run, over
    the box-config apt-get grant, and never prompts."""

    def test_the_upgrade_never_installs_and_never_prompts(self):
        runner, calls = _scripted_runner([(0, "", "")])
        ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        self.assertEqual(len(calls), 1)
        self.assertIn("sudo -n apt-get update -qq", calls[0])
        self.assertIn("sudo -n DEBIAN_FRONTEND=noninteractive", calls[0])
        self.assertIn("apt-get install -y -qq --only-upgrade ca-certificates", calls[0])
        self.assertNotIn("sudo env", calls[0])

    def test_recent_package_lists_skip_the_refresh(self):
        # The refresh ran on every update; lists younger than six hours are reused.
        runner, calls = _scripted_runner([(0, "", "")])
        ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        self.assertIn("-mmin +360", calls[0])
        self.assertIn("|| sudo -n apt-get update -qq; } && ", calls[0])

    def test_the_freshness_check_decides_the_refresh_in_a_real_shell(self):
        import os, subprocess, tempfile
        runner, calls = _scripted_runner([(0, "", "")])
        ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        fresh = calls[0].split("{ ", 1)[1].split(" || ", 1)[0]
        def is_fresh(lists):
            probe = fresh.replace("/var/lib/apt/lists", lists)
            return subprocess.run(["bash", "-c", probe]).returncode == 0

        def touch(lists, name, age_hours=0):
            path = os.path.join(lists, name)
            open(path, "w").close()
            when = time.time() - age_hours * 3600
            os.utime(path, (when, when))

        import time
        with tempfile.TemporaryDirectory() as lists:
            self.assertFalse(is_fresh(lists))
            touch(lists, "archive.ubuntu.com_ubuntu_dists_jammy_InRelease")
            touch(lists, "security.ubuntu.com_ubuntu_dists_jammy-security_InRelease")
            self.assertTrue(is_fresh(lists))
            # One stale distro list is enough to refresh.
            touch(lists, "archive.ubuntu.com_ubuntu_dists_jammy-updates_InRelease", 7)
            self.assertFalse(is_fresh(lists))

    def test_a_fresh_third_party_list_does_not_stand_in_for_the_distro(self):
        import os, subprocess, tempfile, time
        runner, calls = _scripted_runner([(0, "", "")])
        ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        fresh = calls[0].split("{ ", 1)[1].split(" || ", 1)[0]
        with tempfile.TemporaryDirectory() as lists:
            probe = fresh.replace("/var/lib/apt/lists", lists)
            stale = os.path.join(lists, "deb.debian.org_debian_dists_bookworm_InRelease")
            open(stale, "w").close()
            old = time.time() - 7 * 3600
            os.utime(stale, (old, old))
            open(os.path.join(lists, "download.docker.com_linux_ubuntu_dists_jammy_InRelease"), "w").close()
            open(os.path.join(lists, "archive.raspberrypi.com_debian_dists_bookworm_InRelease"), "w").close()
            self.assertNotEqual(subprocess.run(["bash", "-c", probe]).returncode, 0)

    def test_a_new_version_is_reported_as_an_upgrade(self):
        runner, _ = _scripted_runner(
            [(0, "LAGER_CA_BEFORE=20240203\nLAGER_CA_AFTER=20260816ubuntu0.24.04.1\n", "")])
        result = ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "upgraded")
        self.assertEqual(result.message, "ca-certificates 20240203 -> 20260816ubuntu0.24.04.1")

    def test_an_unchanged_version_is_a_noop(self):
        runner, _ = _scripted_runner(
            [(0, "LAGER_CA_BEFORE=20260816ubuntu0.24.04.1\nLAGER_CA_AFTER=20260816ubuntu0.24.04.1\n", "")])
        result = ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "noop")
        self.assertEqual(result.message, "ca-certificates 20260816ubuntu0.24.04.1")

    def test_no_grant_gives_the_manual_fix(self):
        runner, _ = _scripted_runner([(1, "", "sudo: a password is required")])
        result = ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.manual_fix, ops.CA_CERTIFICATES_MANUAL_FIX)

    def test_the_version_lines_survive_a_real_shell(self):
        """The command, run by sh against stub sudo and dpkg-query."""
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "version")
            with open(state, "w") as f:
                f.write("20240203")
            for name, body in (
                ("dpkg-query", f'cat "{state}"'),
                ("sudo", f'case "$*" in *install*) echo 20260816ubuntu0.24.04.1 > "{state}";; esac'),
            ):
                path = os.path.join(tmp, name)
                with open(path, "w") as f:
                    f.write("#!/bin/sh\n" + body + "\n")
                os.chmod(path, 0o755)

            def runner(_ip, cmd, *, stdin=None):
                proc = subprocess.run(
                    ["sh", "-c", cmd], capture_output=True, text=True,
                    env={**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"]})
                return proc.returncode, proc.stdout, proc.stderr

            result = ops.upgrade_ca_certificates("1.2.3.4", ssh_runner=runner)
        self.assertEqual(result.action, "upgraded", result.message)
        self.assertEqual(result.message, "ca-certificates 20240203 -> 20260816ubuntu0.24.04.1")


class HostPackagesProbe(unittest.TestCase):
    """The probe snippet, run for real against stub dpkg-query / systemctl."""

    def _run(self, installed, enabled):
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (
                ("dpkg-query",
                 f'case " {" ".join(installed)} " in *" $3 "*) printf "install ok installed";; '
                 '*) exit 1;; esac'),
                ("systemctl",
                 f'case " {" ".join(enabled)} " in *" $3 "*) exit 0;; *) exit 1;; esac'),
            ):
                path = os.path.join(tmp, name)
                with open(path, "w") as fh:
                    fh.write("#!/bin/sh\n" + body + "\n")
                os.chmod(path, 0o755)
            proc = subprocess.run(
                ["sh"], input=ops.host_packages_probe_snippet(), text=True,
                capture_output=True, env={"PATH": f"{tmp}:/usr/bin:/bin"}, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return dict(ln.split("=", 1) for ln in proc.stdout.splitlines() if "=" in ln)

    def test_present_and_enabled_reports_nothing(self):
        facts = self._run(["bluez"], ["bluetooth"])
        self.assertEqual(facts["LAGER_PROBE_HOST_PKGS_MISSING"], "")
        self.assertEqual(facts["LAGER_PROBE_HOST_SVCS_DISABLED"], "")

    def test_missing_package_and_unit_are_reported(self):
        facts = self._run([], [])
        self.assertEqual(facts["LAGER_PROBE_HOST_PKGS_MISSING"], "bluez")
        self.assertEqual(facts["LAGER_PROBE_HOST_SVCS_DISABLED"], "bluetooth")
