# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Every box must carry a daemon built from the Rust it is actually running.

The daemon was the only compiled artifact on a box that nothing in the
deploy path built. Sources arrived with every `git pull` and were then
ignored: the binary came from running `build_daemon.sh` by hand and `scp`ing
the result to `~/third_party/oscilloscope-daemon`. So a box could sit on a
commit whose Rust it had never compiled, nothing reported the gap, and a
freshly provisioned box had no daemon at all -- plugging in a PicoScope did
nothing, which is the failure this exists to prevent.

The build itself lives in `box/oscilloscope_daemon.sh`, which `start_box.sh`
sources, because that is the one path `lager install`, `lager update`, `box
config apply` and a manual restart all share. What `update.py` owns is
narrower and tested here: noticing that the daemon is stale, so `lager
update` cannot take its "already up to date" early exit and skip
start_box.sh entirely -- and running that same script before the box stops,
against the pulled image or the one built ahead of the stop, so the build
does not count as downtime.

Two properties are load-bearing here, and both are easy to break by
"simplifying" the hash bookkeeping:

  * **The daemon hash is separate from the build hash.** box.Dockerfile does
    not COPY the daemon; start_box.sh bind-mounts it. Folding the Rust tree
    into `_BUILD_HASH_SOURCE_DIRS` would make every Rust edit wipe the ~1 GB
    image and its layer cache to reinstall a 4 MB binary the image never
    contained, turning a one-minute cargo build into a full from-scratch
    rebuild.

  * **`target/` is excluded from the hash.** It is build output, so hashing
    it would mean building changes the hash, every subsequent run sees a
    mismatch, and the box rebuilds the daemon forever.

The PicoTech headers are hashed with the sources. build.rs builds each
PicoScope family whose headers are installed and leaves the others out, so a
box with only libps2000 gets a daemon for its 2204A -- and a box that later
gains another family has to rebuild to drive it.

The shell snippets are executed here rather than string-matched, because
what matters is the digest they produce on a real tree.
"""

import importlib
import os
import shutil
import subprocess
import tempfile
import unittest

_update = importlib.import_module('cli.commands.utility.update')

_daemon_hash_shell_cmd = _update._daemon_hash_shell_cmd
_daemon_needs_build = _update._daemon_needs_build
_rebuild_gate_verdict = _update._rebuild_gate_verdict


def _repo_file(*parts):
    here = os.path.abspath(__file__)          # test/unit/cli/<this file>
    repo = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(here))))
    return os.path.join(repo, *parts)


_DAEMON_SCRIPT = _repo_file('box', 'oscilloscope_daemon.sh')


def _daemon_script_function(name):
    """One function's definition from oscilloscope_daemon.sh, to run in
    isolation."""
    with open(_DAEMON_SCRIPT) as handle:
        text = handle.read()
    body = text[text.index(f'{name}() {{'):]
    return body[:body.index('\n}\n') + 3]


def _daemon_script_assignment(name):
    """One `NAME="..."` line from oscilloscope_daemon.sh."""
    with open(_DAEMON_SCRIPT) as handle:
        for line in handle:
            if line.startswith(f'{name}='):
                return line.rstrip('\n')
    raise AssertionError(f'{name} not found in oscilloscope_daemon.sh')


def _setup_script_assignment(name):
    """One `NAME='...'`/`NAME="..."` line from setup_and_deploy_box.sh."""
    path = _repo_file('cli', 'deployment', 'scripts', 'setup_and_deploy_box.sh')
    with open(path) as handle:
        for line in handle:
            if line.startswith(f'{name}='):
                return line.rstrip('\n')
    raise AssertionError(f'{name} not found in setup_and_deploy_box.sh')


def _make_sysfs(root, *devices):
    """A stand-in for /sys/bus/usb/devices: one device per `vid:pid`, each
    beside an interface directory, which has no idVendor, as on a real box."""
    os.makedirs(root, exist_ok=True)
    for index, device in enumerate(devices):
        vendor, product = device.split(':')
        path = os.path.join(root, f'1-{index + 1}')
        os.makedirs(path)
        os.makedirs(path + ':1.0')
        for name, value in (('idVendor', vendor), ('idProduct', product)):
            with open(os.path.join(path, name), 'w') as handle:
                handle.write(value + '\n')


class DaemonHashCoversRustSources(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.src = os.path.join(self.home, 'box', 'oscilloscope-daemon')
        os.makedirs(os.path.join(self.src, 'daemon', 'src'))
        self.write(os.path.join(self.src, 'Cargo.toml'), '[workspace]\n')
        self.write(os.path.join(self.src, 'daemon', 'src', 'main.rs'),
                   'fn main() {}\n')
        # A stand-in for /opt/picoscope/include, so the machine running the
        # tests cannot change what they hash.
        self.sdk = os.path.join(self.home, 'picoscope-include')
        self.write(os.path.join(self.sdk, 'libps2000', 'ps2000.h'), '/* h */\n')

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as handle:
            handle.write(text)

    def hash(self):
        result = subprocess.run(
            ['bash', '-c', _daemon_hash_shell_cmd(self.sdk)],
            env=dict(os.environ, HOME=self.home),
            capture_output=True, text=True,
        )
        return result.stdout.strip()

    def test_produces_a_hash(self):
        self.assertRegex(self.hash(), r'^[0-9a-f]{64}$')

    def test_stable_across_runs(self):
        self.assertEqual(self.hash(), self.hash())

    def test_editing_rust_changes_the_hash(self):
        before = self.hash()
        self.write(os.path.join(self.src, 'daemon', 'src', 'main.rs'),
                   'fn main() { println!("hi"); }\n')
        self.assertNotEqual(before, self.hash())

    def test_adding_a_file_changes_the_hash(self):
        before = self.hash()
        self.write(os.path.join(self.src, 'daemon', 'src', 'scope.rs'),
                   'pub fn scope() {}\n')
        self.assertNotEqual(before, self.hash())

    def test_deleting_a_file_changes_the_hash(self):
        before = self.hash()
        os.remove(os.path.join(self.src, 'daemon', 'src', 'main.rs'))
        self.assertNotEqual(before, self.hash())

    def test_renaming_a_file_changes_the_hash(self):
        """sha256sum prints the path, so a pure rename must register."""
        before = self.hash()
        os.rename(os.path.join(self.src, 'daemon', 'src', 'main.rs'),
                  os.path.join(self.src, 'daemon', 'src', 'entry.rs'))
        self.assertNotEqual(before, self.hash())

    def test_build_output_is_excluded(self):
        """Otherwise building changes the hash and the box rebuilds forever."""
        before = self.hash()
        self.write(os.path.join(self.src, 'target', 'release', 'daemon'),
                   'ELF\n')
        self.write(os.path.join(self.src, 'target', 'CACHEDIR.TAG'), 'x\n')
        self.assertEqual(before, self.hash())

    def test_absent_tree_yields_empty_not_a_digest_of_nothing(self):
        """A box whose sparse checkout predates the daemon must read empty.

        An empty pipe into sha256sum would hash the empty string and produce
        e3b0c442..., a perfectly stable digest that would then be compared
        against and stored as though it described real sources.
        """
        shutil.rmtree(os.path.join(self.home, 'box'))
        self.assertEqual(self.hash(), '')

    def test_installing_a_family_changes_the_hash(self):
        """Or a box that gains a family keeps the daemon built without it."""
        before = self.hash()
        self.write(os.path.join(self.sdk, 'libps5000a', 'ps5000aApi.h'),
                   '/* h */\n')
        self.assertNotEqual(before, self.hash())

    def test_removing_a_family_changes_the_hash(self):
        before = self.hash()
        shutil.rmtree(os.path.join(self.sdk, 'libps2000'))
        self.assertNotEqual(before, self.hash())

    def test_upgrading_a_header_changes_the_hash(self):
        before = self.hash()
        self.write(os.path.join(self.sdk, 'libps2000', 'ps2000.h'),
                   '/* h, newer */\n')
        self.assertNotEqual(before, self.hash())

    def test_the_shared_header_families_count_too(self):
        """libps3000a builds against a PicoConnectProbes.h from these."""
        for family in ('libps6000a', 'libpsospa'):
            with self.subTest(family=family):
                before = self.hash()
                self.write(os.path.join(self.sdk, family, 'PicoConnectProbes.h'),
                           '/* h */\n')
                self.assertNotEqual(before, self.hash())

    def test_a_family_build_rs_never_reads_changes_nothing(self):
        before = self.hash()
        self.write(os.path.join(self.sdk, 'libps3000', 'ps3000.h'), '/* h */\n')
        self.assertEqual(before, self.hash())

    def test_headers_without_the_sources_still_yield_empty(self):
        shutil.rmtree(os.path.join(self.home, 'box'))
        self.assertEqual(self.hash(), '')


class DaemonHashIsNotTheBuildHash(unittest.TestCase):
    """The image must not be wiped for a change it does not contain."""

    def test_rust_tree_is_absent_from_the_image_build_inputs(self):
        for entry in _update._BUILD_HASH_SOURCE_DIRS:
            self.assertNotIn('oscilloscope-daemon', entry)
        for entry in _update._BUILD_HASH_INPUTS:
            self.assertNotIn('oscilloscope-daemon', entry)

    def test_daemon_hash_does_not_cover_the_python_tree(self):
        """...and the converse: a Python edit must not rebuild the daemon."""
        self.assertNotIn('box/lager', _update._DAEMON_SOURCE_DIR)


class TheTwoHashImplementationsAgree(unittest.TestCase):
    """The digest is computed twice, in two languages, and must not drift.

    oscilloscope_daemon.sh (which start_box.sh sources) computes it locally
    to decide whether to rebuild;
    update.py computes it over SSH to decide whether `lager update` may take
    its "already up to date" early exit. If they disagree, the update forces
    the rebuild path on every run and start_box.sh then declines to build --
    a permanent slow no-op that no single-implementation test would catch.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.src = os.path.join(self.home, 'box', 'oscilloscope-daemon')
        os.makedirs(os.path.join(self.src, 'daemon', 'src'))
        for name, body in (('Cargo.toml', '[workspace]\n'),
                           ('daemon/src/main.rs', 'fn main() {}\n'),
                           ('daemon/build.rs', '// build\n')):
            path = os.path.join(self.src, *name.split('/'))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as handle:
                handle.write(body)
        # Build output must be ignored identically by both.
        noise = os.path.join(self.src, 'target', 'release', 'daemon')
        os.makedirs(os.path.dirname(noise))
        with open(noise, 'w') as handle:
            handle.write('ELF\n')
        # A header in every directory either side reads, plus one neither
        # does: a directory only one of them hashed would show up as a
        # different digest.
        self.sdk = os.path.join(self.home, 'picoscope-include')
        for family in _update._DAEMON_SDK_DIRS + ('libps3000',):
            path = os.path.join(self.sdk, family, 'header.h')
            os.makedirs(os.path.dirname(path))
            with open(path, 'w') as handle:
                handle.write(f'/* {family} */\n')

    def python_side(self):
        result = subprocess.run(
            ['bash', '-c', _daemon_hash_shell_cmd(self.sdk)],
            env=dict(os.environ, HOME=self.home),
            capture_output=True, text=True,
        )
        return result.stdout.strip()

    def shell_side(self):
        """Run oscilloscope_daemon.sh's `oscilloscope_source_hash` in
        isolation."""
        script = (
            f'OSCILLOSCOPE_SRC="{self.src}"\n'
            f'OSCILLOSCOPE_SDK_INCLUDE="{self.sdk}"\n'
            f'{_daemon_script_function("oscilloscope_source_hash")}\n'
            'oscilloscope_source_hash\n'
        )
        result = subprocess.run(['bash', '-c', script],
                                capture_output=True, text=True)
        return result.stdout.strip()

    def test_both_produce_a_digest(self):
        self.assertRegex(self.python_side(), r'^[0-9a-f]{64}$')
        self.assertRegex(self.shell_side(), r'^[0-9a-f]{64}$')

    def test_they_produce_the_same_digest(self):
        self.assertEqual(self.python_side(), self.shell_side())

    def test_they_still_agree_after_a_source_change(self):
        with open(os.path.join(self.src, 'daemon', 'src', 'main.rs'), 'w') as h:
            h.write('fn main() { println!("changed"); }\n')
        self.assertEqual(self.python_side(), self.shell_side())

    def test_they_still_agree_after_a_header_change(self):
        with open(os.path.join(self.sdk, 'libps2000', 'header.h'), 'w') as h:
            h.write('/* newer */\n')
        self.assertEqual(self.python_side(), self.shell_side())

    def test_they_agree_with_no_sdk_installed(self):
        shutil.rmtree(self.sdk)
        self.assertRegex(self.python_side(), r'^[0-9a-f]{64}$')
        self.assertEqual(self.python_side(), self.shell_side())


class StartBoxBuildsWhenStale(unittest.TestCase):
    """Exercise oscilloscope_daemon.sh, sourced as start_box.sh sources it,
    with a stubbed `docker`.

    The block decides whether to compile, and gets three things right or the
    box pays for it on every container start: it must build when there is no
    binary, must NOT build when the recorded hash still matches, and must
    not be fatal when the build fails -- the daemon drives the scopes and
    nothing else, so a box that cannot compile it still has to come up.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.src = os.path.join(self.home, 'oscilloscope-daemon')
        os.makedirs(self.src)
        with open(os.path.join(self.src, 'main.rs'), 'w') as handle:
            handle.write('fn main() {}\n')
        self.third_party = os.path.join(self.home, 'third_party')
        os.makedirs(self.third_party)

        self.bin_dir = os.path.join(self.home, 'bin')
        os.makedirs(self.bin_dir)
        self.marker = os.path.join(self.home, 'docker-was-called')
        fake_docker = os.path.join(self.bin_dir, 'docker')
        with open(fake_docker, 'w') as handle:
            handle.write(
                '#!/bin/sh\n'
                'if [ "$1" = "image" ]; then\n'
                '  echo "$3" >> "$DOCKER_INSPECTED"\n'
                '  [ -n "$FAKE_NO_IMAGE" ] && exit 1\n'
                '  exit 0\n'
                'fi\n'
                'if [ "$1" = "run" ]; then\n'
                '  prev=; for a; do\n'
                '    [ "$a" = sh ] && { echo "$prev" >> "$DOCKER_MARKER"; break; }\n'
                '    prev=$a\n'
                '  done\n'
                '  [ -n "$FAKE_BUILD_FAILS" ] && exit 1\n'
                '  printf FAKE > "$THIRD_PARTY_DIR/.oscilloscope-daemon.new"\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n'
            )
        os.chmod(fake_docker, 0o755)

        self.inspected = os.path.join(self.home, 'docker-inspected')
        # A copy beside the stand-in sources: the script finds them next to
        # itself, as it finds ~/box/oscilloscope-daemon on a box.
        with open(_DAEMON_SCRIPT) as handle:
            self.block = handle.read()
        self.script = os.path.join(self.home, 'oscilloscope_daemon.sh')

        # The block skips the build without the PicoTech headers, so point
        # it at a stand-in SDK that has every family's.
        self.sdk = os.path.join(self.home, 'picoscope-include')
        for header in _update._DAEMON_SDK_HEADERS + (
                _update._DAEMON_SDK_PS3000A_HEADER,):
            self.add_header(header)
        default = 'OSCILLOSCOPE_SDK_INCLUDE="/opt/picoscope/include"'
        self.assertIn(default, self.block)
        self.block = self.block.replace(
            default, f'OSCILLOSCOPE_SDK_INCLUDE="{self.sdk}"')

        # And at a stand-in sysfs, so a PicoScope on the machine running the
        # tests cannot change what the block prints.
        self.sysfs = os.path.join(self.home, 'sysfs')
        _make_sysfs(self.sysfs)
        default = 'USB_SYSFS_DEVICES="/sys/bus/usb/devices"'
        self.assertIn(default, self.block)
        self.block = self.block.replace(
            default, f'USB_SYSFS_DEVICES="{self.sysfs}"')
        with open(self.script, 'w') as handle:
            handle.write(self.block)

    def attach(self, *devices):
        shutil.rmtree(self.sysfs)
        _make_sysfs(self.sysfs, '1d6b:0002', *devices)

    def add_header(self, header):
        path = os.path.join(self.sdk, *header.split('/'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as handle:
            handle.write('/* header */\n')

    def env(self, fail=False, no_image=False, **extra):
        env = dict(
            os.environ,
            PATH=self.bin_dir + os.pathsep + os.environ['PATH'],
            DOCKER_MARKER=self.marker,
            DOCKER_INSPECTED=self.inspected,
            THIRD_PARTY_DIR=self.third_party,
        )
        env.pop('LAGER_DAEMON_IMAGE', None)
        env.update(extra)
        if fail:
            env['FAKE_BUILD_FAILS'] = '1'
        if no_image:
            env['FAKE_NO_IMAGE'] = '1'
        return env

    def run_block(self, fail=False, no_image=False):
        """Source the script, as start_box.sh does."""
        # `set -e` matches start_box.sh, and matters: under it a non-zero
        # exit from a command substitution aborts the script, so a box could
        # fail to start over a daemon it did not even need. `-u` catches a
        # variable the script reads without setting.
        script = (
            'set -eu\n'
            'LAGER_DAEMON_IMAGE=lager\n'
            f'source "{self.script}"\n'
            'echo "daemon=$OSCILLOSCOPE_DAEMON"\n'
        )
        return subprocess.run(['bash', '-c', script],
                              env=self.env(fail=fail, no_image=no_image),
                              capture_output=True, text=True)

    def run_alone(self, image=None, fail=False, no_image=False):
        """Run the script on its own, as `lager update` does before a stop."""
        extra = {'LAGER_DAEMON_IMAGE': image} if image else {}
        return subprocess.run(['bash', self.script],
                              env=self.env(fail=fail, no_image=no_image, **extra),
                              capture_output=True, text=True)

    def images_built_from(self):
        with open(self.marker) as handle:
            return handle.read().split()

    @property
    def built(self):
        return os.path.exists(self.marker)

    def binary(self):
        path = os.path.join(self.third_party, 'oscilloscope-daemon')
        return open(path).read() if os.path.exists(path) else None

    def hash_file(self):
        path = os.path.join(self.third_party, 'oscilloscope-daemon.hash')
        return open(path).read().strip() if os.path.exists(path) else None

    def test_builds_and_installs_when_there_is_no_binary(self):
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.built)
        self.assertEqual(self.binary(), 'FAKE')
        self.assertRegex(self.hash_file() or '', r'^[0-9a-f]{64}$')

    def test_second_run_does_nothing(self):
        self.run_block()
        os.remove(self.marker)
        self.run_block()
        self.assertFalse(
            self.built,
            'rebuilt an up-to-date daemon: every container start would pay')

    def test_a_source_change_rebuilds(self):
        self.run_block()
        os.remove(self.marker)
        with open(os.path.join(self.src, 'main.rs'), 'w') as handle:
            handle.write('fn main() { println!("new"); }\n')
        self.run_block()
        self.assertTrue(self.built)

    def test_build_output_does_not_trigger_a_rebuild(self):
        """The exclusion that stops an infinite rebuild loop."""
        self.run_block()
        os.remove(self.marker)
        target = os.path.join(self.src, 'target', 'release')
        os.makedirs(target)
        with open(os.path.join(target, 'daemon'), 'w') as handle:
            handle.write('ELF')
        self.run_block()
        self.assertFalse(self.built)

    def test_a_failed_build_is_not_fatal_and_retries(self):
        result = self.run_block(fail=True)
        self.assertEqual(result.returncode, 0, 'a failed build stopped the box')
        self.assertIn('WARNING', result.stdout)
        # No hash recorded and no half-written binary left mountable.
        self.assertIsNone(self.hash_file())
        self.assertIsNone(self.binary())
        self.assertFalse(os.path.exists(
            os.path.join(self.third_party, '.oscilloscope-daemon.new')))

        os.remove(self.marker)
        self.run_block()
        self.assertTrue(self.built, 'a failed build was not retried')
        self.assertEqual(self.binary(), 'FAKE')

    def test_absent_sources_are_a_no_op(self):
        shutil.rmtree(self.src)
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.built)

    def test_missing_sdk_headers_still_build_a_daemon_for_rigol_scopes(self):
        """Without the headers the daemon drives SCPI scopes only, which a
        box with a Rigol and no PicoScope needs as much as one with both."""
        shutil.rmtree(self.sdk)
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.built)
        self.assertNotIn('WARNING', result.stdout)
        self.assertIsNotNone(self.hash_file())

    def test_missing_sdk_with_a_picoscope_attached_warns(self):
        """The failure a scope user would otherwise first see as ECONNREFUSED."""
        shutil.rmtree(self.sdk)
        self.attach('0ce9:1007')
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.built)
        self.assertIn('WARNING', result.stdout)
        self.assertIn('cannot drive it', result.stdout)
        self.assertIn(_update._PICOTECH_APT_REPO, result.stdout)
        self.assertIn('apt-get install libps2000', result.stdout)
        self.assertIn('lager install', result.stdout)

    def test_a_2000_series_scope_names_only_its_package(self):
        shutil.rmtree(self.sdk)
        self.attach('0ce9:1007')
        result = self.run_block()
        self.assertRegex(result.stdout, r'\blibps2000\b')
        for package in _update._PICOTECH_APT_PACKAGES[1:]:
            self.assertNotRegex(result.stdout, rf'\b{package}\b')

    def test_an_unmapped_scope_names_every_package(self):
        shutil.rmtree(self.sdk)
        self.attach('0ce9:1012')
        result = self.run_block()
        self.assertIn('WARNING', result.stdout)
        for package in _update._PICOTECH_APT_PACKAGES:
            self.assertRegex(result.stdout, rf'\b{package}\b')

    def test_missing_sdk_with_another_vendors_device_stays_quiet(self):
        shutil.rmtree(self.sdk)
        self.attach('1366:0101')
        result = self.run_block()
        self.assertNotIn('WARNING', result.stdout)
        self.assertTrue(self.built)

    def test_a_built_daemon_with_a_picoscope_attached_says_nothing(self):
        self.attach('0ce9:1007')
        result = self.run_block()
        self.assertTrue(self.built)
        self.assertNotIn('unavailable', result.stdout)

    def test_one_family_is_enough_to_build(self):
        """A box with only libps2000 still gets a daemon for its 2204A."""
        shutil.rmtree(self.sdk)
        self.add_header('libps2000/ps2000.h')
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.built)
        self.assertEqual(self.binary(), 'FAKE')

    def test_installing_another_family_rebuilds_on_the_next_start(self):
        shutil.rmtree(self.sdk)
        self.add_header('libps2000/ps2000.h')
        self.run_block()
        os.remove(self.marker)
        self.add_header('libps5000a/ps5000aApi.h')
        self.run_block()
        self.assertTrue(self.built, 'kept a daemon built without ps5000a')

    def test_ps3000a_alone_builds_without_it(self):
        """Its headers include a PicoConnectProbes.h it does not ship, so the
        daemon's build leaves it out, and builds for the Rigol regardless."""
        shutil.rmtree(self.sdk)
        self.add_header('libps3000a/ps3000aApi.h')
        self.run_block()
        self.assertTrue(self.built)

    def test_ps3000a_builds_beside_a_shared_probes_header(self):
        shutil.rmtree(self.sdk)
        self.add_header('libps3000a/ps3000aApi.h')
        self.add_header('libps6000a/PicoConnectProbes.h')
        self.run_block()
        self.assertTrue(self.built)

    def test_installing_the_headers_builds_on_the_next_start(self):
        shutil.rmtree(self.sdk)
        self.run_block()
        for header in _update._DAEMON_SDK_HEADERS:
            self.add_header(header)
        self.run_block()
        self.assertTrue(self.built)
        self.assertEqual(self.binary(), 'FAKE')

    def test_an_up_to_date_daemon_says_nothing_about_headers(self):
        self.run_block()
        result = self.run_block()
        self.assertNotIn('PicoTech', result.stdout)

    def test_removing_the_sdk_rebuilds_without_picoscope_support(self):
        """The headers are part of what the daemon was built from."""
        self.run_block()
        os.remove(self.marker)
        shutil.rmtree(self.sdk)
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.built)
        self.assertEqual(self.binary(), 'FAKE')

    def test_sourced_it_builds_from_the_lager_image_and_names_the_binary(self):
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.images_built_from(), ['lager'])
        self.assertIn(
            f'daemon={os.path.join(self.third_party, "oscilloscope-daemon")}',
            result.stdout)

    def test_alone_it_builds_from_the_image_it_is_given(self):
        """`lager update` hands it the pulled digest ref, which is not yet
        tagged `lager` while the old container is still serving."""
        ref = 'ghcr.io/example/lager-box@sha256:' + 'a' * 64
        result = self.run_alone(image=ref)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.images_built_from(), [ref])
        with open(self.inspected) as handle:
            self.assertEqual(handle.read().split(), [ref])
        self.assertEqual(self.binary(), 'FAKE')

    def test_a_build_alone_leaves_the_following_start_nothing_to_do(self):
        """The point of running it before the stop: the start after it
        finds the hash current and does not build with the box down."""
        self.run_alone(image='pulled@sha256:' + 'b' * 64)
        os.remove(self.marker)
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.built, 'start_box.sh rebuilt a current daemon')

    def test_alone_a_current_daemon_exits_zero(self):
        self.run_alone()
        os.remove(self.marker)
        result = self.run_alone()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.built)

    def test_alone_a_failed_build_exits_one(self):
        result = self.run_alone(fail=True)
        self.assertEqual(result.returncode, _update._DAEMON_SCRIPT_FAILED)
        self.assertIsNone(self.hash_file())

    def test_alone_a_missing_image_exits_two_and_builds_nothing(self):
        result = self.run_alone(image='gone@sha256:' + 'c' * 64, no_image=True)
        self.assertEqual(result.returncode, _update._DAEMON_SCRIPT_SKIPPED)
        self.assertFalse(self.built)

    def test_alone_absent_sources_exit_two(self):
        shutil.rmtree(self.src)
        result = self.run_alone()
        self.assertEqual(result.returncode, _update._DAEMON_SCRIPT_SKIPPED)
        self.assertFalse(self.built)

    def test_alone_a_binary_that_cannot_be_replaced_exits_one(self):
        """A build whose rename fails leaves the old binary, as stale as
        before: reporting it current would stop every caller retrying."""
        fake_mv = os.path.join(self.bin_dir, 'mv')
        with open(fake_mv, 'w') as handle:
            handle.write('#!/bin/sh\nexit 1\n')
        os.chmod(fake_mv, 0o755)
        self.addCleanup(os.remove, fake_mv)
        result = self.run_alone()
        self.assertEqual(result.returncode, _update._DAEMON_SCRIPT_FAILED)
        self.assertIsNone(self.hash_file())
        self.assertFalse(os.path.exists(
            os.path.join(self.third_party, '.oscilloscope-daemon.new')))
        self.assertIn('could not replace', result.stdout)

    def test_the_build_relinks_against_the_image_it_runs_in(self):
        """The target volume is shared across images. Removing the old
        binary first makes cargo relink it inside the image given, instead
        of answering "Finished" with one linked in an earlier image."""
        self.assertIn(
            "cd /src && rm -f /daemon-target/release/daemon && cargo build --release",
            self.block)

    def test_sourced_a_failed_build_does_not_stop_the_caller(self):
        result = self.run_block(fail=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('daemon=', result.stdout)


class StartBoxSourcesTheDaemonScript(unittest.TestCase):
    """start_box.sh owns no copy of the build: it sources the one script, and
    always against the `lager` tag its `docker run` starts, whatever the
    environment says."""

    def setUp(self):
        with open(_repo_file('box', 'start_box.sh')) as handle:
            self.text = handle.read()

    def test_the_build_is_not_duplicated_in_start_box_sh(self):
        for name in ('build_oscilloscope_daemon()', 'oscilloscope_source_hash()',
                     'picotech_headers_present()', 'cargo build'):
            self.assertNotIn(name, self.text)

    def test_it_sources_the_script_with_the_lager_image(self):
        source = self.text.index('source "$SCRIPT_DIR/oscilloscope_daemon.sh"')
        pin = self.text.rindex('LAGER_DAEMON_IMAGE=lager\n', 0, source)
        self.assertNotIn('\nfi', self.text[pin:source])
        # And mounts the binary it names afterwards.
        self.assertLess(source, self.text.index(
            'OSCILLOSCOPE_MOUNT="-v $OSCILLOSCOPE_DAEMON:'))


class UpdateBuildsTheDaemonBeforeTheStop(unittest.TestCase):
    """`lager update` runs the box's own oscilloscope_daemon.sh on a pulled
    update, before Step 8 stops the container."""

    def test_the_command_runs_the_boxs_script_with_the_pulled_image(self):
        ref = 'ghcr.io/example/lager-box@sha256:' + 'd' * 64
        cmd = _update._daemon_prebuild_cmd(ref)
        self.assertIn('cd ~/box', cmd)
        self.assertIn(f'LAGER_DAEMON_IMAGE={ref} bash ./oscilloscope_daemon.sh', cmd)

    def test_a_tree_without_the_script_skips(self):
        """A target version older than the script: start_box.sh builds."""
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        os.makedirs(os.path.join(home, 'box'))
        result = subprocess.run(
            ['sh', '-c', _update._daemon_prebuild_cmd('x@sha256:' + 'e' * 64)],
            env=dict(os.environ, HOME=home), capture_output=True, text=True)
        self.assertEqual(result.returncode, _update._DAEMON_SCRIPT_SKIPPED)

    def test_the_verdicts(self):
        verdict = _update._daemon_prebuild_verdict
        self.assertEqual(verdict(0), ('OK', 'green'))
        self.assertIn('skipped', verdict(_update._DAEMON_SCRIPT_SKIPPED)[0])
        self.assertIn('FAILED', verdict(_update._DAEMON_SCRIPT_FAILED)[0])
        self.assertIn('FAILED', verdict(255)[0])

    def test_it_runs_after_the_preflight_and_before_the_stop(self):
        with open(_repo_file('cli', 'commands', 'utility', 'update.py')) as handle:
            text = handle.read()
        prebuild = text.index('_daemon_prebuild_cmd(\n')  # the call, not the def
        self.assertLess(text.index('./start_box.sh --preflight'), prebuild)
        self.assertLess(prebuild, text.index("'docker stop lager pigpio"))
        # On both paths: the pulled digest, or the image the build before the
        # stop just tagged `lager`.
        guard = text.rindex('\n    if ', 0, prebuild)
        self.assertEqual(text[guard:text.index('\n', guard + 1)].strip(),
                         'if daemon_build_wanted:')
        self.assertIn("_digest_ref(image_ref, pulled.digest) if pulled else 'lager'",
                      text[prebuild:prebuild + 200])


class TheHeaderChecksAgree(unittest.TestCase):
    """oscilloscope_daemon.sh, update.py and the deploy script must agree on
    whether the SDK is there.

    If update.py saw headers that oscilloscope_daemon.sh does not, every
    `lager update` would take the rebuild path for a build the script then
    skips: the loop the header check exists to break. If the deploy script
    accepted a tree the daemon script rejects, `lager install` would report the
    SDK installed on a box that never gets a daemon.
    """

    def setUp(self):
        self.include = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.include, ignore_errors=True)

    def path(self, header):
        return os.path.join(self.include, *header.split('/'))

    def install(self, *headers):
        """Make the stand-in SDK hold exactly `headers`."""
        shutil.rmtree(self.include)
        os.makedirs(self.include)
        for header in headers:
            os.makedirs(os.path.dirname(self.path(header)), exist_ok=True)
            with open(self.path(header), 'w') as handle:
                handle.write('/* header */\n')

    def python_side(self):
        result = subprocess.run(
            ['sh', '-c', _update._daemon_headers_shell_cmd(self.include)],
            capture_output=True, text=True,
        )
        return result.stdout.strip()

    def shell_side(self):
        """Run oscilloscope_daemon.sh's `picotech_headers_present` in
        isolation."""
        script = (
            'set -eu\n'
            f'OSCILLOSCOPE_SDK_INCLUDE="{self.include}"\n'
            f'{_daemon_script_function("picotech_headers_present")}\n'
            'if picotech_headers_present; then echo 1; else echo 0; fi\n'
        )
        result = subprocess.run(['bash', '-c', script],
                                capture_output=True, text=True)
        return result.stdout.strip()

    def deploy_side(self):
        """Run setup_and_deploy_box.sh's PICOSCOPE_HEADERS_CHECK, as the box's
        shell would over ssh."""
        line = _setup_script_assignment('PICOSCOPE_HEADERS_CHECK')
        default = 'i=/opt/picoscope/include;'
        self.assertIn(default, line)
        script = (
            line.replace(default, f'i={self.include};') + '\n'
            'if sh -c "$PICOSCOPE_HEADERS_CHECK"; then echo 1; else echo 0; fi\n'
        )
        result = subprocess.run(['bash', '-c', script],
                                capture_output=True, text=True)
        return result.stdout.strip()

    def assert_both(self, expected, *headers):
        self.install(*headers)
        self.assertEqual(self.python_side(), expected, f'update.py, {headers}')
        self.assertEqual(self.shell_side(), expected, f'oscilloscope_daemon.sh, {headers}')
        self.assertEqual(self.deploy_side(), expected,
                         f'setup_and_deploy_box.sh, {headers}')

    def test_both_find_a_complete_sdk(self):
        self.assert_both('1', *_update._DAEMON_SDK_HEADERS,
                         _update._DAEMON_SDK_PS3000A_HEADER,
                         *_update._DAEMON_SDK_PROBES_HEADERS)

    def test_both_accept_any_one_family_alone(self):
        for header in _update._DAEMON_SDK_HEADERS:
            with self.subTest(header=header):
                self.assert_both('1', header)

    def test_both_want_a_probes_header_beside_ps3000a(self):
        self.assert_both('0', _update._DAEMON_SDK_PS3000A_HEADER)
        for probes in _update._DAEMON_SDK_PROBES_HEADERS:
            with self.subTest(probes=probes):
                self.assert_both('1', _update._DAEMON_SDK_PS3000A_HEADER, probes)

    def test_both_ignore_families_the_daemon_does_not_build(self):
        self.assert_both('0', 'libps3000/ps3000.h', 'libps6000a/ps6000aApi.h',
                         'libps6000a/PicoConnectProbes.h')

    def test_both_notice_no_sdk_at_all(self):
        shutil.rmtree(self.include)
        self.assertEqual(self.python_side(), '0')
        self.assertEqual(self.shell_side(), '0')
        self.assertEqual(self.deploy_side(), '0')

    def test_a_lib_only_sdk_counts_as_missing(self):
        """A box with the libraries and no headers still has no daemon."""
        self.assert_both('0', 'libps2000/libps2000.so')


class TheDeviceChecksAgree(unittest.TestCase):
    """oscilloscope_daemon.sh and update.py must agree on which PicoScopes
    are attached and what to install for them, or one names a package the
    other does not, or warns where the other stays quiet."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.sysfs = os.path.join(self.root, 'devices')

    def python_products(self):
        result = subprocess.run(
            ['sh', '-c', _update._pico_products_shell_cmd(self.sysfs)],
            capture_output=True, text=True,
        )
        return result.stdout.strip()

    def shell(self, call):
        script = (
            'set -eu\n'
            f'USB_SYSFS_DEVICES="{self.sysfs}"\n'
            f'{_daemon_script_assignment("PICOTECH_APT_PACKAGES")}\n'
            f'{_daemon_script_function("picotech_products")}\n'
            f'{_daemon_script_function("picotech_device_attached")}\n'
            f'{_daemon_script_function("picotech_packages_needed")}\n'
            f'{call}\n'
        )
        result = subprocess.run(['bash', '-c', script],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def assert_both(self, products, packages, *devices):
        _make_sysfs(self.sysfs, *devices)
        self.assertEqual(self.python_products(), products, f'update.py, {devices}')
        self.assertEqual(self.shell('picotech_products'), products,
                         f'oscilloscope_daemon.sh, {devices}')
        self.assertEqual(
            self.shell('if picotech_device_attached; then echo 1; else echo 0; fi'),
            '1' if products else '0')
        if products:
            self.assertEqual(
                ' '.join(_update._picotech_packages_needed(products.split())),
                packages, f'update.py packages, {devices}')
            self.assertEqual(self.shell('picotech_packages_needed'), packages,
                             f'oscilloscope_daemon.sh packages, {devices}')

    def test_both_see_a_2000_series_scope(self):
        self.assert_both('1007', 'libps2000', '1d6b:0002', '0ce9:1007', '1366:0101')

    def test_two_of_the_same_scope_name_its_package_once(self):
        self.assert_both('1007', 'libps2000', '0ce9:1007', '0ce9:1007')

    def test_an_unmapped_scope_gets_every_package(self):
        self.assert_both('1007 1012', ' '.join(_update._PICOTECH_APT_PACKAGES),
                         '0ce9:1007', '0ce9:1012')

    def test_both_ignore_other_vendors(self):
        self.assert_both('', '', '1d6b:0002', '1366:0101', '0ce90:1007')

    def test_both_handle_no_devices(self):
        self.assert_both('', '')

    def test_both_handle_no_sysfs(self):
        self.assertEqual(self.python_products(), '')
        self.assertEqual(self.shell('picotech_products'), '')

    def test_the_product_maps_agree(self):
        """Every id update.py maps is mapped the same way in
        oscilloscope_daemon.sh."""
        for pid, package in _update._PICOTECH_PRODUCT_PACKAGES.items():
            with self.subTest(pid=pid):
                shutil.rmtree(self.sysfs, ignore_errors=True)
                self.assert_both(pid, package, f'0ce9:{pid}')


class TheSdkPackageListsAgree(unittest.TestCase):
    """The packages the deploy installs, CI builds against, and the warnings
    name are one list. A warning naming a package the deploy never installs
    sends the operator after the wrong fix."""

    def test_deploy_installs_what_update_names(self):
        line = _setup_script_assignment('PICOSCOPE_PACKAGES')
        packages = line.split('=', 1)[1].strip('"').split()
        self.assertEqual(tuple(packages), _update._PICOTECH_APT_PACKAGES)

    def test_deploy_and_ci_use_the_repo_update_names(self):
        for parts in (('cli', 'deployment', 'scripts', 'setup_and_deploy_box.sh'),
                      ('.github', 'workflows', 'rust-checks.yml')):
            with open(_repo_file(*parts)) as handle:
                text = handle.read()
            with self.subTest(file=parts[-1]):
                self.assertIn(f'{_update._PICOTECH_APT_REPO} picoscope main', text)
                self.assertNotIn('labs.picotech.com/debian/', text)

    def test_ci_installs_every_package(self):
        with open(_repo_file('.github', 'workflows', 'rust-checks.yml')) as handle:
            text = handle.read()
        install = text[text.index('apt-get install -y --no-install-recommends \\'):]
        install = install[:install.index('\n', install.index('libps2000 '))]
        self.assertEqual(tuple(install.split()[-len(_update._PICOTECH_APT_PACKAGES):]),
                         _update._PICOTECH_APT_PACKAGES)

    def test_the_daemon_script_lists_the_same_packages_and_repo(self):
        line = _daemon_script_assignment('PICOTECH_APT_PACKAGES')
        self.assertEqual(tuple(line.split('=', 1)[1].strip('"').split()),
                         _update._PICOTECH_APT_PACKAGES)
        line = _daemon_script_assignment('PICOTECH_APT_REPO')
        self.assertEqual(line.split('=', 1)[1].strip('"'),
                         _update._PICOTECH_APT_REPO)

    def test_no_message_says_to_build_the_daemon_by_hand(self):
        """start_box.sh builds it; telling an operator to build and copy it
        sends them down a path that predates that."""
        for script in ('start_box.sh', 'oscilloscope_daemon.sh'):
            with open(_repo_file('box', script)) as handle:
                self.assertNotIn('Build and copy', handle.read(), script)

    def test_every_mapped_package_is_one_the_deploy_installs(self):
        for package in _update._PICOTECH_PRODUCT_PACKAGES.values():
            self.assertIn(package, _update._PICOTECH_APT_PACKAGES)


class ScopeSdkWarning(unittest.TestCase):
    """What `lager update` says when a PicoScope cannot get a daemon."""

    def warning(self, **facts):
        return _update._scope_sdk_warning(facts)

    def test_warns_with_a_picoscope_and_no_headers(self):
        text = self.warning(DAEMON_SDK_HEADERS='0', DAEMON_PICO_PRODUCTS='1007')
        self.assertIn('unavailable', text)
        self.assertIn(_update._PICOTECH_APT_REPO, text)
        self.assertIn('apt-get install libps2000`', text)
        self.assertIn('`lager update` without --skip-picoscope', text)

    def test_does_not_send_the_operator_back_to_lager_install(self):
        """`lager update` installs the SDK itself now; install is once per box."""
        text = self.warning(DAEMON_SDK_HEADERS='0', DAEMON_PICO_PRODUCTS='1007')
        self.assertNotIn('lager install', text)

    def test_names_only_the_package_a_2000_series_needs(self):
        text = self.warning(DAEMON_SDK_HEADERS='0', DAEMON_PICO_PRODUCTS='1007')
        for package in _update._PICOTECH_APT_PACKAGES[1:]:
            self.assertNotRegex(text, rf'\b{package}\b')

    def test_names_every_package_for_an_unmapped_scope(self):
        text = self.warning(DAEMON_SDK_HEADERS='0', DAEMON_PICO_PRODUCTS='1012')
        for package in _update._PICOTECH_APT_PACKAGES:
            self.assertRegex(text, rf'\b{package}\b')

    def test_quiet_without_a_picoscope(self):
        self.assertIsNone(self.warning(DAEMON_SDK_HEADERS='0',
                                       DAEMON_PICO_PRODUCTS=''))

    def test_quiet_with_headers_installed(self):
        self.assertIsNone(self.warning(DAEMON_SDK_HEADERS='1',
                                       DAEMON_PICO_PRODUCTS='1007'))

    def test_quiet_when_either_fact_was_not_probed(self):
        """An older probe says nothing about this box."""
        self.assertIsNone(self.warning(DAEMON_PICO_PRODUCTS='1007'))
        self.assertIsNone(self.warning(DAEMON_SDK_HEADERS='0'))


class UpdateInstallsTheSdk(unittest.TestCase):
    """Step 7d: `lager update` installs the PicoTech SDK on a box with none,
    as `lager install` does, so install is needed once per box."""

    def test_wanted_on_every_box_without_headers(self):
        """Not only with a PicoScope attached: a scope has to work the moment
        it is plugged in."""
        for products in ('', '1007'):
            with self.subTest(products=products):
                self.assertTrue(_update._picotech_sdk_wanted(
                    {'DAEMON_SDK_HEADERS': '0', 'DAEMON_PICO_PRODUCTS': products},
                    skip_picoscope=False))

    def test_not_wanted_with_headers_skip_or_an_old_probe(self):
        for facts, skip in (({'DAEMON_SDK_HEADERS': '1'}, False),
                            ({'DAEMON_SDK_HEADERS': '0'}, True),
                            ({}, False),
                            ({'DAEMON_SDK_HEADERS': ''}, False)):
            with self.subTest(facts=facts, skip=skip):
                self.assertFalse(_update._picotech_sdk_wanted(
                    facts, skip_picoscope=skip))

    def test_every_sudo_in_the_repo_setup_is_a_grant_install_writes(self):
        """A box installed with v0.55.0 or later then adds the repo without a
        password. A command that drifts from its grant prompts on every box."""
        path = _repo_file('cli', 'deployment', 'scripts', 'setup_and_deploy_box.sh')
        with open(path) as handle:
            grants = {line.split('NOPASSWD: ', 1)[1].rstrip('\n')
                      for line in handle if 'ALL=(ALL) NOPASSWD: ' in line}
        steps = _update._picotech_repo_setup_cmd().split(' && ')
        file_ops = [s[len('sudo '):] for s in steps if s.startswith('sudo /bin/')]
        self.assertEqual(len(file_ops), 6)
        for op in file_ops:
            with self.subTest(op=op):
                self.assertIn(op, grants)

    def test_the_apt_get_matches_the_setenv_grant(self):
        """`sudo env ... apt-get` runs /usr/bin/env, which nothing grants."""
        apt = _update._picotech_repo_setup_cmd().split(' && ')[0]
        self.assertTrue(apt.startswith('sudo DEBIAN_FRONTEND=noninteractive '))
        self.assertNotIn('sudo env', _update._picotech_repo_setup_cmd())

    def test_the_repo_is_the_one_install_adds(self):
        path = _repo_file('cli', 'deployment', 'scripts', 'setup_and_deploy_box.sh')
        with open(path) as handle:
            text = handle.read()
        self.assertIn(f'wget -O- {_update._PICOTECH_KEY_URL} | gpg --dearmor', text)
        self.assertIn(f"'{_update._PICOTECH_SOURCES_LINE}'", text)
        self.assertIn(_update._PICOTECH_SOURCES_LINE, _update._picotech_repo_setup_cmd())

    def _step(self, *, repo_ready, answers=()):
        calls = []
        answers = list(answers)

        def runner(_ip, cmd):
            calls.append(cmd)
            return answers.pop(0) if answers else (0, '', '')

        result = _update._picotech_sdk_step(
            'benchtest@192.0.2.4', 'benchtest', runner, repo_ready=repo_ready)
        return result, calls

    def test_installs_every_package_without_prompting(self):
        (status, color, warning), calls = self._step(repo_ready=True)
        self.assertTrue(status.startswith('OK') and color == 'green')
        self.assertIsNone(warning)
        self.assertEqual(len(calls), 1)
        self.assertIn('apt-get install -y --no-install-recommends '
                      + ' '.join(_update._PICOTECH_APT_PACKAGES), calls[0])
        self.assertNotIn('sudo ', calls[0].replace('sudo -n ', ''))

    def test_no_repo_installs_nothing_and_says_why(self):
        (status, _color, warning), calls = self._step(repo_ready=False)
        self.assertEqual(status, 'FAILED')
        self.assertEqual(calls, [])
        self.assertIn('labs.picotech.com', warning)
        self.assertIn('--skip-picoscope', warning)

    def test_a_failed_install_names_the_command_to_run(self):
        (status, _color, warning), _calls = self._step(
            repo_ready=True, answers=[(1, '', 'sudo: a password is required')])
        self.assertEqual(status, 'FAILED')
        self.assertIn('benchtest@192.0.2.4', warning)
        self.assertTrue(warning.endswith(
            'sudo apt-get install -y ' + ' '.join(_update._PICOTECH_APT_PACKAGES)))

    def test_update_has_a_skip_picoscope_flag(self):
        names = {p.name for p in _update.update.params}
        self.assertIn('skip_picoscope', names)


class DaemonBuildDecision(unittest.TestCase):
    BASE = {
        'DAEMON_SOURCE_HASH': 'aaa',
        'DAEMON_BINARY': '1',
        'DAEMON_HASH_STORED': 'aaa',
    }

    def decide(self, force=False, **overrides):
        facts = dict(self.BASE, **overrides)
        return _daemon_needs_build(facts, force=force)

    def test_up_to_date_does_not_build(self):
        build, _reason = self.decide()
        self.assertFalse(build)

    def test_changed_rust_builds(self):
        build, reason = self.decide(DAEMON_SOURCE_HASH='bbb')
        self.assertTrue(build)
        self.assertIn('changed', reason)

    def test_missing_binary_builds(self):
        build, _reason = self.decide(DAEMON_BINARY='0')
        self.assertTrue(build)

    def test_a_box_with_no_scope_still_gets_a_daemon(self):
        """The point of the whole feature.

        Gating on a PicoScope being present at update time means provisioning
        a box, plugging a scope in afterwards, and finding it does nothing --
        so scope presence is not consulted at all. Asserted by giving the
        decision both answers and requiring it not to care, which a test
        that merely passed ``PICOSCOPE='0'`` would not: an ignored key looks
        the same as a misspelled one.
        """
        for attached in ('0', '1'):
            self.assertEqual(
                self.decide(DAEMON_BINARY='0', PICOSCOPE=attached),
                self.decide(DAEMON_BINARY='0'),
            )
            self.assertTrue(self.decide(DAEMON_BINARY='0',
                                        PICOSCOPE=attached)[0])
            self.assertTrue(self.decide(DAEMON_SOURCE_HASH='bbb',
                                        PICOSCOPE=attached)[0])

    def test_absent_sources_never_build(self):
        build, reason = self.decide(DAEMON_SOURCE_HASH='')
        self.assertFalse(build)
        self.assertIn('no daemon sources', reason)

    def test_unrecorded_hash_rebuilds_once(self):
        """Adopts a hand-deployed binary of unknown provenance."""
        build, reason = self.decide(DAEMON_HASH_STORED='')
        self.assertTrue(build)
        self.assertIn('by hand', reason)

    def test_force_builds_even_when_current(self):
        build, reason = self.decide(force=True)
        self.assertTrue(build)
        self.assertIn('force', reason)

    def test_missing_sdk_headers_still_build(self):
        """start_box.sh builds a daemon for the Rigol without them, and a
        build that succeeds records its hash, so it is not repeated."""
        for overrides in ({'DAEMON_BINARY': '0'},
                          {'DAEMON_HASH_STORED': ''},
                          {'DAEMON_SOURCE_HASH': 'bbb'}):
            with self.subTest(**overrides):
                build, _reason = self.decide(DAEMON_SDK_HEADERS='0', **overrides)
                self.assertTrue(build)

    def test_installed_sdk_headers_change_nothing(self):
        self.assertEqual(self.decide(DAEMON_BINARY='0', DAEMON_SDK_HEADERS='1'),
                         self.decide(DAEMON_BINARY='0'))

    def test_a_probe_without_the_header_fact_still_builds(self):
        """Fail open: an unknown answer must not switch the feature off."""
        build, _reason = self.decide(DAEMON_BINARY='0')
        self.assertTrue(build)
        build, _reason = self.decide(DAEMON_BINARY='0', DAEMON_SDK_HEADERS='')
        self.assertTrue(build)


class DaemonBuildTakesTheRebuildPath(unittest.TestCase):
    """A stale daemon must not be hidden by the "already up to date" exit.

    The binary is bind-mounted, so it can only be swapped while the
    container is down -- which only the rebuild path arranges.
    """

    IN_SYNC = dict(
        git_sync_confirmed=True, needs_pull=False, needs_flatten=False,
        hash_mismatch=False, force=False,
    )

    def test_daemon_change_alone_forces_a_rebuild(self):
        verdict = _rebuild_gate_verdict(
            {'LAGER_RUNNING': '1'}, daemon_needs_build=True, **self.IN_SYNC)
        self.assertEqual(verdict, 'rebuild')

    def test_nothing_to_do_still_skips(self):
        verdict = _rebuild_gate_verdict(
            {'LAGER_RUNNING': '1'}, daemon_needs_build=False, **self.IN_SYNC)
        self.assertEqual(verdict, 'skip')

    def test_the_flag_defaults_off_for_existing_callers(self):
        verdict = _rebuild_gate_verdict({'LAGER_RUNNING': '1'}, **self.IN_SYNC)
        self.assertEqual(verdict, 'skip')

    def test_a_box_without_the_sdk_still_builds_its_daemon(self):
        """No daemon and no headers: one is built, for the Rigol."""
        facts = {'LAGER_RUNNING': '1', 'DAEMON_SOURCE_HASH': 'aaa',
                 'DAEMON_BINARY': '0', 'DAEMON_SDK_HEADERS': '0'}
        wanted, _reason = _daemon_needs_build(facts, force=False)
        verdict = _rebuild_gate_verdict(
            facts, daemon_needs_build=wanted, **self.IN_SYNC)
        self.assertEqual(verdict, 'rebuild')


class ProbeReportsDaemonFacts(unittest.TestCase):
    """The decision needs four facts, and they ride the existing probe.

    Every placeholder must be substituted: an unexpanded `__DAEMON_HASH_CMD__`
    would be executed by the box's shell as a command name, and the fact
    would come back empty -- which reads as "no daemon sources" and silently
    disables the whole feature.
    """

    def setUp(self):
        self.script = _update._probe_shell_script()

    def test_no_placeholders_survive(self):
        self.assertNotIn('__DAEMON_HASH_CMD__', self.script)
        self.assertNotIn('__DAEMON_HEADERS_CMD__', self.script)
        self.assertNotIn('__PICO_VENDOR_ID__', self.script)
        self.assertNotIn('__DAEMON_PICO_CMD__', self.script)

    def test_every_fact_the_decision_reads_is_emitted(self):
        for key in ('DAEMON_SOURCE_HASH', 'DAEMON_HASH_STORED',
                    'DAEMON_BINARY', 'DAEMON_SDK_HEADERS',
                    'DAEMON_PICO_PRODUCTS'):
            self.assertIn(f'{_update._PROBE_PREFIX}{key}=', self.script)

    def test_the_header_fact_reads_the_installed_sdk(self):
        self.assertIn(_update._daemon_headers_shell_cmd(), self.script)
        self.assertIn('/opt/picoscope/include/libps2000/ps2000.h',
                      self.script)

    def test_the_device_fact_reads_sysfs(self):
        self.assertIn(_update._pico_products_shell_cmd(), self.script)

    def test_the_script_is_valid_shell(self):
        result = subprocess.run(['bash', '-n'], input=self.script,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_probe_parses_the_daemon_facts_back_out(self):
        facts = _update._parse_probe_output(
            'LAGER_PROBE_DAEMON_SOURCE_HASH=abc123\n'
            'LAGER_PROBE_DAEMON_BINARY=1\n'
            'some motd banner line\n'
        )
        self.assertEqual(facts.get('DAEMON_SOURCE_HASH'), 'abc123')
        self.assertEqual(facts.get('DAEMON_BINARY'), '1')


if __name__ == '__main__':
    unittest.main()
