# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager update --check` previews the daemon, udev and modprobe.d work from the
target ref, not from the box's working tree.

The probe runs before the fetch, so every fact it reads from ~/box describes
the tree the box is on now. The real update checks the target ref out and
reads those files again, so on a large version jump a --check that kept the
probe's values disagreed with the update it previewed: it promised a daemon
rebuild the update skipped, or called the udev rules in sync when the update
installed new ones. --check fetches the target ref already; these tests
cover reading the same facts at that ref with `git show`, which changes
nothing in the working tree.

The shell snippets run against a real git repository with HOME pointed at a
temporary directory; the SSH runner is a mock.
"""

import importlib
import inspect
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_update = importlib.import_module('cli.commands.utility.update')


def _git(cwd, *args):
    subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com',
         '-c', 'commit.gpgsign=false', *args],
        cwd=cwd, check=True, capture_output=True)


class _BoxRepo(unittest.TestCase):
    """~/box as a git checkout of an old commit, with a `target` branch
    that changes the daemon sources, the udev rules and the blacklist."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.box = os.path.join(self.home, 'box')
        self.sdk = os.path.join(self.home, 'picoscope-include')
        self.etc = os.path.join(self.home, 'etc')
        self.write(os.path.join(self.sdk, 'libps2000', 'ps2000.h'), '/* h */\n')
        os.makedirs(self.box)
        _git(self.box, 'init', '-q', '-b', 'main')
        self.commit({
            'box/oscilloscope-daemon/Cargo.toml': '[workspace]\n',
            'box/oscilloscope-daemon/daemon/src/main.rs': 'fn main() {}\n',
            'box/udev_rules/99-instrument.rules': 'OLD RULES\n',
            'box/modprobe_d/blacklist-usbtmc.conf': 'blacklist usbtmc\n',
        })
        _git(self.box, 'checkout', '-q', '-b', 'target')
        self.commit({
            'box/oscilloscope-daemon/daemon/src/main.rs': 'fn main() { new(); }\n',
            'box/udev_rules/99-instrument.rules': 'NEW RULES\n',
            'box/modprobe_d/blacklist-usbtmc.conf': 'blacklist usbtmc\n# v2\n',
        })
        _git(self.box, 'checkout', '-q', 'main')
        self.flatten()
        # Installed copies match the OLD tree: the probe says "in sync".
        self.write(os.path.join(self.etc, 'udev.rules'), 'OLD RULES\n')
        self.write(os.path.join(self.etc, 'blacklist.conf'), 'blacklist usbtmc\n')

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as handle:
            handle.write(text)

    def commit(self, files):
        for rel, text in files.items():
            self.write(os.path.join(self.box, rel), text)
        _git(self.box, 'add', '-A')
        _git(self.box, 'commit', '-q', '-m', 'c')

    def flatten(self):
        """The post-update layout: box/oscilloscope-daemon -> ~/box/..."""
        dest = os.path.join(self.box, 'oscilloscope-daemon')
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(os.path.join(self.box, 'box', 'oscilloscope-daemon'), dest)

    def sh(self, cmd):
        return subprocess.run(
            ['sh', '-c', cmd], env=dict(os.environ, HOME=self.home),
            capture_output=True, text=True)

    def working_hash(self):
        return self.sh(_update._daemon_hash_shell_cmd(self.sdk)).stdout.strip()

    def ref_hash(self, ref):
        return self.sh(
            _update._daemon_hash_at_ref_shell_cmd(ref, self.sdk)).stdout.strip()


class DaemonHashAtRef(_BoxRepo):
    def test_matches_the_working_tree_hash_after_checking_the_ref_out(self):
        at_ref = self.ref_hash('target')
        self.assertRegex(at_ref, r'^[0-9a-f]{64}$')
        _git(self.box, 'checkout', '-q', 'target')
        self.flatten()
        self.assertEqual(at_ref, self.working_hash())

    def test_matches_the_current_tree_at_head(self):
        self.assertEqual(self.ref_hash('HEAD'), self.working_hash())

    def test_differs_from_the_pre_fetch_tree_when_the_rust_changed(self):
        self.assertNotEqual(self.ref_hash('target'), self.working_hash())

    def test_leaves_the_working_tree_alone(self):
        before = self.sh('git -C ~/box status --porcelain; git -C ~/box rev-parse HEAD').stdout
        self.ref_hash('target')
        self.assertEqual(
            before,
            self.sh('git -C ~/box status --porcelain; git -C ~/box rev-parse HEAD').stdout)

    def test_a_ref_without_daemon_sources_hashes_to_nothing(self):
        _git(self.box, 'checkout', '-q', '--orphan', 'bare')
        _git(self.box, 'rm', '-rq', '--cached', '.')
        self.write(os.path.join(self.box, 'README.md'), 'x\n')
        _git(self.box, 'add', 'README.md')
        _git(self.box, 'commit', '-q', '-m', 'bare')
        self.assertEqual(self.ref_hash('bare'), '')

    def test_a_ref_with_shell_metacharacters_is_refused(self):
        self.assertEqual(_update._daemon_hash_at_ref_shell_cmd('x;rm -rf ~'), 'echo ""')


class InstalledFileAtRef(_BoxRepo):
    def facts(self, ref):
        out = self.sh(_update._installed_file_at_ref_shell_cmd(
            ref, 'box/udev_rules/99-instrument.rules',
            os.path.join(self.etc, 'udev.rules'))).stdout
        return dict(line.split('=', 1) for line in out.split())

    def test_in_sync_at_the_current_commit(self):
        self.assertEqual(self.facts('main'), {'SRC': '1', 'SYNC': '1'})

    def test_new_rules_at_the_target_read_as_needing_an_update(self):
        self.assertEqual(self.facts('target'), {'SRC': '1', 'SYNC': '0'})

    def test_a_ref_without_the_file(self):
        out = self.sh(_update._installed_file_at_ref_shell_cmd(
            'target', 'box/udev_rules/missing.rules',
            os.path.join(self.etc, 'udev.rules'))).stdout
        self.assertEqual(out.split(), ['SRC=0', 'SYNC=0'])


class TargetRefFactsReplaceTheProbe(_BoxRepo):
    """The whole round trip, with the installed paths pointed at the test
    tree, folded over facts the probe gathered from the old tree."""

    def run_against_box(self, git_ref):
        cmd = (_update._target_ref_facts_shell_cmd(git_ref)
               .replace(_update._UDEV_RULES_INSTALLED, os.path.join(self.etc, 'udev.rules'))
               .replace(_update._MODPROBE_CONF_INSTALLED, os.path.join(self.etc, 'blacklist.conf'))
               .replace(_update._DAEMON_SDK_INCLUDE, self.sdk))
        result = self.sh(cmd)
        return SimpleNamespace(returncode=result.returncode, stdout=result.stdout)

    def probe_facts(self):
        old_hash = self.working_hash()
        return {
            'DAEMON_SOURCE_HASH': old_hash, 'DAEMON_HASH_STORED': old_hash,
            'DAEMON_BINARY': '1',
            'UDEV_SRC_PATH': '/x/udev_rules', 'UDEV_SRC_RULES': '1', 'UDEV_IN_SYNC': '1',
            'MODPROBE_SRC_PATH': '/x/modprobe_d', 'MODPROBE_SRC_CONFS': '1',
            'MODPROBE_IN_SYNC': '1',
        }

    def test_check_sees_the_targets_daemon_and_rules(self):
        facts = self.probe_facts()
        # The pre-fetch tree: nothing to do.
        self.assertFalse(_update._daemon_needs_build(facts, force=False)[0])
        self.assertEqual(_update._udev_state(facts), 'in sync')

        _update._read_target_ref_facts(lambda cmd: self.run_against_box('target'),
                                       'target', facts)

        self.assertEqual(_update._daemon_needs_build(facts, force=False),
                         (True, 'Rust sources or PicoTech headers changed'))
        self.assertEqual(_update._udev_state(facts), 'update needed')
        self.assertEqual(_update._modprobe_state(facts), 'update needed')

    def test_check_does_not_promise_a_rebuild_the_update_skips(self):
        # The daemon was already built from the target's sources (stored hash
        # = target), but the box's tree is still the old one.
        facts = self.probe_facts()
        facts['DAEMON_HASH_STORED'] = self.ref_hash('target')
        self.assertTrue(_update._daemon_needs_build(facts, force=False)[0])
        _update._read_target_ref_facts(lambda cmd: self.run_against_box('target'),
                                       'target', facts)
        self.assertEqual(_update._daemon_needs_build(facts, force=False),
                         (False, 'daemon up to date'))

    def test_a_failed_read_keeps_the_probe_values(self):
        facts = self.probe_facts()
        before = dict(facts)
        _update._read_target_ref_facts(
            mock.Mock(return_value=SimpleNamespace(returncode=255, stdout='')),
            'target', facts)
        self.assertEqual(facts, before)

    def test_a_ref_the_box_cannot_resolve_keeps_the_probe_values(self):
        # The snippet still exits 0 here; the absent-looking reads must not
        # turn into "no daemon sources" and "rules file missing".
        facts = self.probe_facts()
        before = dict(facts)
        result = self.run_against_box('no-such-ref')
        self.assertEqual((result.returncode, result.stdout), (0, ''))
        _update._read_target_ref_facts(lambda cmd: result, 'no-such-ref', facts)
        self.assertEqual(facts, before)

    def test_a_ref_with_shell_metacharacters_keeps_the_probe_values(self):
        facts = self.probe_facts()
        before = dict(facts)
        _update._read_target_ref_facts(
            lambda cmd: self.sh(cmd), 'x;rm -rf ~', facts)
        self.assertEqual(facts, before)

    def test_partial_output_replaces_only_what_was_answered(self):
        facts = self.probe_facts()
        _update._apply_target_ref_facts('noise\nUDEV_SRC=1\nUDEV_SYNC=0\n', facts)
        self.assertEqual(facts['UDEV_IN_SYNC'], '0')
        self.assertEqual(facts['MODPROBE_IN_SYNC'], '1')
        self.assertEqual(facts['DAEMON_SOURCE_HASH'], self.probe_facts()['DAEMON_SOURCE_HASH'])


class CheckReadsTheTargetRef(unittest.TestCase):
    def test_the_check_preview_reads_the_target_ref_before_the_daemon_verdict(self):
        source = inspect.getsource(_update)
        check = source.index('    if check:\n        if progress:\n            progress.finish(success=True)')
        read = source.index('_read_target_ref_facts(run_ssh_command_with_output', check)
        verdict = source.index('_daemon_needs_build(\n            facts, force=force)', check)
        self.assertLess(read, verdict)


if __name__ == '__main__':
    unittest.main()
