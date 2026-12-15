# Copyright 2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Tests for the update flow's rebuild gate: probe parsing, the build-hash
mismatch predicate, and the early-exit verdict (including container liveness).
"""
import ast
import importlib
import inspect
import os
import shutil
import stat
import subprocess

import pytest

from cli.commands.utility.update import (
    _REGISTRY_TIMEOUT,
    _acquire_box_image,
    _box_image_pull_enabled,
    _box_image_ref_for_version,
    _build_hash_at_ref_shell_cmd,
    _build_hash_mismatch,
    _build_hash_shell_cmd,
    _deployed_version_stale,
    _resolve_image_digest_on_box,
    _resolve_image_digest_on_box_cmd,
    _format_duration,
    _docker_build_line_summary,
    _parse_probe_output,
    _deps_preview,
    _probe_shell_script,
    _digest_ref,
    _docker_inspect_label_cmd,
    _docker_pull_cmd,
    _docker_tag_cmd,
    _docker_untag_cmd,
    _pull_miss_is_actionable,
    _pull_shell_script,
    _rebuild_gate_verdict,
    _undetermined_exit_code,
    _resolve_image_digest,
    resolve_version_ref,
    _state_file_write_cmd,
    _image_cleanup_cmd,
    _should_clear_build_cache,
    _usb202_state,
)


class TestStateFileWriteCmd:
    """The one writer for /etc/lager state files, shared with `lager install`.

    install used to write the version and ref files through sudo over `ssh -t`
    via fixed names in /tmp and never checked the result; update wrote the
    version file in place. Both now go through this snippet, so these tests run
    it for real against a scratch directory.
    """

    @staticmethod
    def _bash(cmd):
        return subprocess.run(['bash', '-c', cmd], capture_output=True, text=True)

    @pytest.mark.parametrize('bad', ['saved_nets.json', '../passwd', 'version/../x', ''])
    def test_only_state_files_are_accepted(self, bad):
        with pytest.raises(ValueError):
            _state_file_write_cmd(bad, 'x')

    @pytest.mark.parametrize('name', ['version', 'ref', 'build-hash', 'image-source'])
    def test_no_sudo_and_no_fixed_tmp_path(self, name):
        cmd = _state_file_write_cmd(name, 'x', skip_if_identical=True)
        assert 'sudo' not in cmd
        assert '/tmp/' not in cmd
        assert f'mktemp /etc/lager/.{name}.XXXXXX' in cmd
        assert f'mv -f "$tmp" /etc/lager/{name}' in cmd

    @pytest.mark.parametrize('skip', [False, True])
    def test_snippet_is_valid_shell(self, skip):
        cmd = _state_file_write_cmd('ref', 'main@85c1b64', skip_if_identical=skip)
        assert subprocess.run(['bash', '-n', '-c', cmd]).returncode == 0

    @pytest.mark.parametrize('content', [
        '0.46.2|0.46.2',
        "de/it's-a-branch@85c1b64",
        'two  spaces and a tab\t',
        '$(touch pwned)',
        '`touch pwned`',
        '"double" and \\n backslash',
    ])
    def test_content_is_written_verbatim_and_never_expanded(self, tmp_path, content):
        cmd = _state_file_write_cmd('ref', content, directory=str(tmp_path))
        result = subprocess.run(['bash', '-c', cmd], capture_output=True,
                                text=True, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / 'ref').read_text() == content + '\n'
        assert not (tmp_path / 'pwned').exists()
        assert list(tmp_path.glob('.ref.*')) == [], 'temporary file left behind'

    def test_replaces_a_file_that_cannot_be_written_in_place(self, tmp_path):
        # The www-data-owned build-hash case: the file refuses a write, the
        # directory does not. A rename needs only the directory.
        target = tmp_path / 'build-hash'
        target.write_text('old\n')
        target.chmod(0o444)
        result = self._bash(_state_file_write_cmd(
            'build-hash', 'new', directory=str(tmp_path)))
        assert result.returncode == 0, result.stderr
        assert target.read_text() == 'new\n'

    def test_falls_back_to_in_place_when_the_directory_is_read_only(self, tmp_path):
        # A box whose /etc/lager predates the group-writable layout, with the
        # world-writable version file an older install left: the old in-place
        # write worked there, so the replacement must not regress it.
        target = tmp_path / 'version'
        target.write_text('old\n')
        target.chmod(0o666)
        tmp_path.chmod(0o555)
        try:
            result = self._bash(_state_file_write_cmd(
                'version', 'new', directory=str(tmp_path)))
        finally:
            tmp_path.chmod(0o755)
        assert result.returncode == 0, result.stderr
        assert target.read_text() == 'new\n'
        assert list(tmp_path.glob('.version.*')) == []

    @pytest.mark.skipif(getattr(os, 'geteuid', lambda: -1)() == 0,
                        reason='root writes through any file mode')
    def test_fails_when_nothing_can_be_written(self, tmp_path):
        target = tmp_path / 'version'
        target.write_text('old\n')
        target.chmod(0o444)
        tmp_path.chmod(0o555)
        try:
            result = self._bash(_state_file_write_cmd(
                'version', 'new', directory=str(tmp_path)))
        finally:
            tmp_path.chmod(0o755)
            target.chmod(0o644)
        assert result.returncode != 0
        assert target.read_text() == 'old\n'

    def test_skip_if_identical_leaves_a_matching_file_alone(self, tmp_path):
        target = tmp_path / 'version'
        target.write_text('0.46.2|0.46.2\n')
        inode = target.stat().st_ino
        assert self._bash(_state_file_write_cmd(
            'version', '0.46.2|0.46.2', skip_if_identical=True,
            directory=str(tmp_path))).returncode == 0
        assert target.stat().st_ino == inode, 'a matching file was replaced'
        assert self._bash(_state_file_write_cmd(
            'version', '0.47.0|0.47.0', skip_if_identical=True,
            directory=str(tmp_path))).returncode == 0
        assert target.read_text() == '0.47.0|0.47.0\n'

    def test_update_writes_every_state_file_through_it(self):
        import importlib
        import inspect
        import re
        # By module path: `cli.commands.utility.update` as an attribute is the
        # click command, which shadows the module of the same name.
        update = importlib.import_module('cli.commands.utility.update')
        src = inspect.getsource(update._update_logic)
        for name in ('version', 'build-hash', 'image-source', 'ref'):
            assert re.search(rf"_state_file_write_cmd\(\s*'{name}'", src), name
        assert 'mktemp /etc/lager/' not in src, 'a hand-rolled state-file writer remains'

    def test_the_ref_write_skips_identical_content(self):
        """A run that changes nothing must leave /etc/lager/ref alone.

        The version write has always passed `skip_if_identical`; the ref write
        did not, so every no-op update replaced the file with the same bytes.
        That moves its mtime, which is the only evidence of when the ref last
        actually changed -- and an already-up-to-date run is exactly when
        someone is asking what the box is running.
        """
        import importlib
        import inspect
        import re
        update = importlib.import_module('cli.commands.utility.update')
        src = inspect.getsource(update._update_logic)
        call = re.search(r"_state_file_write_cmd\(\s*'ref',[^)]*\)", src)
        assert call, 'the ref write moved; this test no longer checks anything'
        assert 'skip_if_identical=True' in call.group(0), (
            'the ref write rewrites identical content, moving the file mtime'
        )


class TestTheVersionIsRecordedAfterTheContainerStarts:
    """A failed version write must not leave the box with no container.

    The write used to run between the teardown and Step 11, and exited 1 on
    failure -- so an immutable file, a full disk or a read-only /etc left the
    box with its old container gone and nothing started in its place. `lager
    install` already records state after the box is up; update now matches it.
    """

    @staticmethod
    def _source():
        import importlib
        import inspect
        update = importlib.import_module('cli.commands.utility.update')
        return inspect.getsource(update._update_logic)

    def test_the_write_follows_the_container_start(self):
        src = self._source()
        start = src.index('# Step 11: Start container')
        write = src.index('if not write_box_version_file(box_cli_version):')
        assert write > start, (
            'the version write runs before the container starts, so a failed '
            'write exits with the box down'
        )

    def test_the_manual_fix_no_longer_tells_the_operator_to_use_sudo(self):
        """The hint outlived the change that made the write sudo-free.

        Checked across the whole function rather than the part after Step 11:
        slicing there passed on the old code too, because the hint sat above
        that line. /etc/lager is group-writable and setgid, so the manual fix
        is a plain redirect.
        """
        assert 'sudo tee /etc/lager/version' not in self._source()


IN_SYNC = dict(
    git_sync_confirmed=True,
    needs_pull=False,
    needs_flatten=False,
    hash_mismatch=False,
    force=False,
)

SHA_A = 'a' * 64
SHA_B = 'b' * 64


class TestParseProbeOutput:
    @pytest.mark.parametrize('raw', ['1', '0', ''])
    def test_lager_running_values_pass_through(self, raw):
        facts = _parse_probe_output(f'LAGER_PROBE_LAGER_RUNNING={raw}\n')
        assert facts['LAGER_RUNNING'] == raw

    def test_absent_key_stays_absent(self):
        facts = _parse_probe_output('LAGER_PROBE_ETC_VERSION=1.2.3\n')
        assert 'LAGER_RUNNING' not in facts

    def test_noise_lines_ignored(self):
        stdout = 'Welcome to the box\nLAGER_PROBE_LAGER_RUNNING=1\nsudo lecture\n'
        assert _parse_probe_output(stdout) == {'LAGER_RUNNING': '1'}

    def test_probe_script_emits_liveness_fact(self):
        assert 'LAGER_PROBE_LAGER_RUNNING=' in _probe_shell_script()


class TestBuildHashMismatch:
    def test_changed_inputs_mismatch(self):
        assert _build_hash_mismatch(SHA_A, SHA_B)

    def test_matching_inputs_no_mismatch(self):
        assert not _build_hash_mismatch(SHA_A, SHA_A)

    def test_failed_sentinel_forces_mismatch(self):
        # A failed build stores 'FAILED'; any real recomputed sha must mismatch
        # so the retry rebuilds instead of early-exiting.
        assert _build_hash_mismatch(SHA_A, 'FAILED')

    def test_absent_stored_hash_skips_auto_invalidation(self):
        assert not _build_hash_mismatch(SHA_A, '')

    def test_unmeasurable_new_hash_skips_auto_invalidation(self):
        assert not _build_hash_mismatch('', SHA_A)


class TestRebuildGateVerdict:
    def test_in_sync_and_running_skips(self):
        assert _rebuild_gate_verdict({'LAGER_RUNNING': '1'}, **IN_SYNC) == 'skip'

    def test_container_down_blocks_skip(self):
        # The reported failure: a prior update removed the containers and died
        # mid-build; source reads as in-sync but nothing is running.
        assert _rebuild_gate_verdict({'LAGER_RUNNING': '0'}, **IN_SYNC) == 'container-down'

    @pytest.mark.parametrize('facts', [{}, {'LAGER_RUNNING': ''}])
    def test_unknown_liveness_fails_open(self, facts):
        assert _rebuild_gate_verdict(facts, **IN_SYNC) == 'skip'

    def test_turning_usb202_on_or_off_rebuilds_an_in_sync_box(self):
        # The library is in the image or not, so the choice needs a build.
        assert _rebuild_gate_verdict(
            {'LAGER_RUNNING': '1'}, **IN_SYNC, usb202_change=True) == 'rebuild'

    @pytest.mark.parametrize('override', [
        dict(git_sync_confirmed=False),
        dict(needs_pull=True),
        dict(needs_flatten=True),
        dict(hash_mismatch=True),
        dict(force=True),
    ])
    def test_source_divergence_rebuilds_regardless_of_liveness(self, override):
        args = {**IN_SYNC, **override}
        for facts in ({'LAGER_RUNNING': '1'}, {'LAGER_RUNNING': '0'}, {}):
            assert _rebuild_gate_verdict(facts, **args) == 'rebuild'

    def test_failed_sentinel_feeds_through_to_rebuild(self):
        mismatch = _build_hash_mismatch(SHA_A, 'FAILED')
        args = {**IN_SYNC, 'hash_mismatch': mismatch}
        assert _rebuild_gate_verdict({'LAGER_RUNNING': '1'}, **args) == 'rebuild'


class TestDeployedVersionStale:
    def test_matching_versions_not_stale(self):
        assert not _deployed_version_stale('0.32.1', '0.32.1|0.32.1')

    def test_tree_ahead_of_deploy_is_stale(self):
        # The tree-ahead-of-deploy state: a prior update pulled the new code
        # but exited before the rebuild, so the container still serves the
        # version last recorded by a successful update.
        assert _deployed_version_stale('0.32.1', '0.32.0|0.32.1')

    def test_legacy_value_without_cli_part(self):
        assert not _deployed_version_stale('0.31.0', '0.31.0')
        assert _deployed_version_stale('0.32.0', '0.31.0')

    @pytest.mark.parametrize('etc_raw', ['', None, '   ', '|0.32.1'])
    def test_unknown_deployed_fails_open(self, etc_raw):
        assert not _deployed_version_stale('0.32.1', etc_raw)

    def test_unknown_tree_version_fails_open(self):
        assert not _deployed_version_stale('', '0.32.0|0.32.0')


class TestProbeLivenessSnippet:
    """Run the real probe script against a stubbed `docker` to pin the
    liveness fact's tri-state contract at the shell level.

    The script is designed to exit 0 and emit a value (possibly empty) for
    every fact regardless of what is installed on the host, so executing it
    verbatim also guards against a syntax error sneaking into the heredoc.
    """

    def _probe_facts(self, tmp_path, docker_body):
        shim_dir = tmp_path / 'bin'
        shim_dir.mkdir()
        shim = shim_dir / 'docker'
        shim.write_text(f'#!/bin/sh\n{docker_body}\n')
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, PATH=f'{shim_dir}:{os.environ["PATH"]}')
        result = subprocess.run(
            ['sh'], input=_probe_shell_script(), text=True,
            capture_output=True, env=env, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return _parse_probe_output(result.stdout)

    def test_running_container_reports_1(self, tmp_path):
        facts = self._probe_facts(tmp_path, 'printf "lager\\nstout\\n"')
        assert facts['LAGER_RUNNING'] == '1'

    def test_substring_named_container_does_not_count(self, tmp_path):
        # `docker ps --filter name=lager` matches substrings, so a container
        # named e.g. `lagertest` comes back from the filter; only an exact
        # `lager` row may count as the box container.
        facts = self._probe_facts(tmp_path, 'printf "lagertest\\n"')
        assert facts['LAGER_RUNNING'] == '0'

    def test_no_rows_reports_0(self, tmp_path):
        facts = self._probe_facts(tmp_path, ':')
        assert facts['LAGER_RUNNING'] == '0'

    def test_docker_failure_reports_unknown(self, tmp_path):
        facts = self._probe_facts(tmp_path, 'exit 1')
        assert facts['LAGER_RUNNING'] == ''


class TestProbeHostCliFacts:
    def test_probe_script_emits_all_host_cli_keys(self):
        script = _probe_shell_script()
        for key in (
            'HOST_CLI_VERSION', 'HOST_VENV_DIR', 'HOST_PY_VERSION',
            'HOST_ENSUREPIP', 'HOST_BOX_CLI_DIR',
        ):
            assert f'LAGER_PROBE_{key}=' in script, key

    def test_splice_placeholder_fully_replaced(self):
        assert '__HOST_CLI_PROBE__' not in _probe_shell_script()

    def test_parser_round_trips_host_keys(self):
        facts = _parse_probe_output(
            'LAGER_PROBE_HOST_CLI_VERSION=0.32.5\n'
            'LAGER_PROBE_HOST_VENV_DIR=1\n'
        )
        assert facts['HOST_CLI_VERSION'] == '0.32.5'
        assert facts['HOST_VENV_DIR'] == '1'

    def test_old_probe_output_leaves_host_keys_absent(self):
        # Callers must tolerate probe output that predates the host-CLI facts.
        facts = _parse_probe_output('LAGER_PROBE_ETC_VERSION=1.2.3\n')
        assert 'HOST_CLI_VERSION' not in facts


class TestProbeHostPackageFacts:
    """Step 7c (host packages, BlueZ) reads these two keys. The probe must
    always emit both, so a missing key means "not probed", never "missing"."""

    def test_probe_script_emits_both_keys(self):
        script = _probe_shell_script()
        assert 'LAGER_PROBE_HOST_PKGS_MISSING=' in script
        assert 'LAGER_PROBE_HOST_SVCS_DISABLED=' in script
        assert '__HOST_PACKAGES_PROBE__' not in script

    def test_the_whole_probe_reports_them_when_run(self, tmp_path):
        # Stub dpkg-query / systemctl as absent-or-negative: bluez reads as
        # missing and its unit as disabled, whatever machine runs this.
        shim_dir = tmp_path / 'bin'
        shim_dir.mkdir()
        for name in ('docker', 'dpkg-query', 'systemctl'):
            shim = shim_dir / name
            shim.write_text('#!/bin/sh\nexit 1\n')
            shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, PATH=f'{shim_dir}:{os.environ["PATH"]}')
        result = subprocess.run(['sh'], input=_probe_shell_script(), text=True,
                                capture_output=True, env=env, timeout=30)
        assert result.returncode == 0, result.stderr
        facts = _parse_probe_output(result.stdout)
        assert facts['HOST_PKGS_MISSING'] == 'bluez'
        assert facts['HOST_SVCS_DISABLED'] == 'bluetooth'


class TestDepsPreviewAtTargetRef:
    """`--check` must hash the *target* ref when a pull is pending.

    Field repro: a box ~120 commits behind whose pre-pull Dockerfile still
    matched the stored hash. The preview read that as "cache valid / ~90s";
    the pull then changed the Dockerfile and the real update took ~6 min.
    """

    # Everything that is not about the target ref, held constant.
    BASE = dict(force=False, needs_flatten=False, is_rollback=False,
                commits_ahead=0)

    def test_forward_jump_target_mismatch_reports_fresh_build(self):
        status, rebuild_certain, _ = _deps_preview(
            SHA_A, SHA_A,          # pre-pull tree still matches stored
            target_hash=SHA_B,     # ref about to be checked out differs
            needs_pull=True,
            **self.BASE,
        )
        assert rebuild_certain is True
        assert 'target Dockerfile' in status

    def test_forward_jump_target_match_reports_cache_valid(self):
        status, rebuild_certain, _ = _deps_preview(
            SHA_A, SHA_A, target_hash=SHA_A, needs_pull=True, **self.BASE,
        )
        assert rebuild_certain is False
        assert 'target matches' in status

    def test_unmeasurable_target_is_unknown_not_cache_valid(self):
        status, _, _ = _deps_preview(
            SHA_A, SHA_A, target_hash='', needs_pull=True, **self.BASE,
        )
        assert 'unknown until pull' in status
        assert 'cache valid' not in status

    def test_in_sync_uses_working_tree_hash(self):
        status, rebuild_certain, _ = _deps_preview(
            SHA_B, SHA_A, target_hash='', needs_pull=False, **self.BASE,
        )
        assert rebuild_certain is True
        assert 'Dockerfile, requirements or box source changed' in status

    def test_flatten_still_wins_over_a_matching_target_hash(self):
        # Regression guard for the reconciliation of this change with the
        # flatten fix. A box on the old `box/` subdir layout rebuilds
        # whatever the target digest says, because the flatten moves every
        # source path. Reading the target ref must not resurrect the "cache
        # valid" claim that `needs_flatten` exists to prevent.
        status, rebuild_certain, _ = _deps_preview(
            SHA_A, SHA_A,
            target_hash=SHA_A,
            needs_pull=True,
            force=False, needs_flatten=True, is_rollback=False,
            commits_ahead=0,
        )
        assert rebuild_certain is True
        assert 'cache valid' not in status
        assert 'flatten' in status


class TestBuildHashAtRefShellCmd:
    def test_emits_git_show_for_dockerfile_blob(self):
        script = _build_hash_at_ref_shell_cmd('origin/main')
        assert 'git show origin/main:box/lager/docker/box.Dockerfile' in script
        assert 'git cat-file -e origin/main:box/lager/docker/box.Dockerfile' in script

    def test_emits_source_tree_walk(self):
        # Must match main's `_BUILD_HASH_SOURCE_DIRS` composition or --check
        # spuriously reports a rebuild against stored hashes that include
        # every file under ~/box/lager.
        script = _build_hash_at_ref_shell_cmd('origin/main')
        assert 'git ls-tree -r --name-only origin/main box/lager' in script

    def test_rejects_metacharacters(self):
        assert _build_hash_at_ref_shell_cmd('main; rm -rf /') == 'echo ""'
        assert _build_hash_at_ref_shell_cmd('') == 'echo ""'

    def test_uses_only_posix_shell_constructs(self):
        # The remote login shell may be dash. Bash pattern substitution and
        # `printf -v` both silently changed the digest under /bin/sh.
        script = _build_hash_at_ref_shell_cmd('origin/main')
        assert 'printf -v' not in script
        assert '/#' not in script


@pytest.mark.skipif(
    shutil.which('sha256sum') is None,
    reason='needs GNU sha256sum (present on boxes and CI; macOS ships shasum)',
)
class TestBuildHashAtRefMatchesWorkingTree:
    """Execute both hashers under ``sh`` against a fake box layout.

    This is the invariant #12 depends on: the target-ref digest must equal the
    working-tree digest that `/etc/lager/build-hash` stores, or every --check
    would report a spurious rebuild. Verified end-to-end (real git, real
    sha256sum, dash-compatible) rather than by asserting on substrings.
    """

    DOCKERFILE_GIT_PATH = 'box/lager/docker/box.Dockerfile'
    DOCKERFILE_TREE_PATH = 'lager/docker/box.Dockerfile'
    SOURCE_GIT_PATH = 'box/lager/nets/net.py'
    SOURCE_TREE_PATH = 'lager/nets/net.py'

    def _fake_box(self, tmp_path, dockerfile_body, source_body='print("ok")\n'):
        """Build $HOME/box as the boxes have it: git tracks the `box/` prefix,
        the working tree is the flattened layout. Includes a source file so
        the `_BUILD_HASH_SOURCE_DIRS` walk is exercised (not just Dockerfile).
        """
        home = tmp_path / 'home'
        box = home / 'box'
        for rel, body in (
            (self.DOCKERFILE_GIT_PATH, dockerfile_body),
            (self.DOCKERFILE_TREE_PATH, dockerfile_body),
            (self.SOURCE_GIT_PATH, source_body),
            (self.SOURCE_TREE_PATH, source_body),
        ):
            path = box / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        env = dict(os.environ, HOME=str(home))
        run = lambda *args: subprocess.run(
            args, cwd=box, env=env, capture_output=True, text=True, timeout=30,
        )
        run('git', 'init', '-q', '-b', 'main')
        run('git', 'config', 'user.email', 'test@example.com')
        run('git', 'config', 'user.name', 'test')
        run('git', 'add', self.DOCKERFILE_GIT_PATH, self.SOURCE_GIT_PATH)
        commit = run('git', 'commit', '-q', '-m', 'dockerfile')
        assert commit.returncode == 0, commit.stderr
        return home, env

    def _sh(self, snippet, env, cwd):
        result = subprocess.run(
            ['sh'], input=snippet, text=True, capture_output=True,
            env=env, cwd=cwd, timeout=30,
        )
        return result.stdout.strip()

    def test_ref_digest_equals_working_tree_digest(self, tmp_path):
        home, env = self._fake_box(tmp_path, 'FROM python:3.12-slim\n')
        working = self._sh(_build_hash_shell_cmd(), env, home / 'box')
        at_ref = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env, home)
        assert working, 'working-tree hasher produced nothing'
        assert at_ref == working

    def test_ref_digest_differs_when_target_dockerfile_changes(self, tmp_path):
        home, env = self._fake_box(tmp_path, 'FROM python:3.12-slim\n')
        before = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env, home)
        box = home / 'box'
        (box / self.DOCKERFILE_GIT_PATH).write_text('FROM python:3.13-slim\n')
        subprocess.run(
            ['git', 'commit', '-qam', 'bump base'], cwd=box, env=env,
            capture_output=True, text=True, timeout=30,
        )
        after = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env, home)
        # The forward-jump case: working tree still matches the stored hash
        # while the ref about to be checked out does not.
        working = self._sh(_build_hash_shell_cmd(), env, box)
        assert after != before
        assert after != working

    def test_ref_digest_differs_when_source_file_changes(self, tmp_path):
        home, env = self._fake_box(tmp_path, 'FROM python:3.12-slim\n')
        before = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env, home)
        box = home / 'box'
        (box / self.SOURCE_GIT_PATH).write_text('print("changed")\n')
        subprocess.run(
            ['git', 'commit', '-qam', 'touch source'], cwd=box, env=env,
            capture_output=True, text=True, timeout=30,
        )
        after = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env, home)
        assert after != before

    def test_missing_ref_yields_empty_not_a_bogus_digest(self, tmp_path):
        home, env = self._fake_box(tmp_path, 'FROM python:3.12-slim\n')
        assert self._sh(_build_hash_at_ref_shell_cmd('no-such-ref'), env, home) == ''

    def test_the_digest_does_not_depend_on_the_home_directory(self, tmp_path):
        """Two boxes with identical trees must agree, whatever the login user.

        `sha256sum` prints the path beside each digest, and both hashers fed it
        absolute paths under $HOME. So the same commit hashed differently under
        /home/alice/box and /home/bob/box, and the next `lager update` after a
        login-user change saw a build-hash mismatch and rebuilt an image that
        had not changed. Hashing paths relative to ~/box removes the only
        varying part while keeping renames visible.
        """
        home_a, env_a = self._fake_box(tmp_path / 'a', 'FROM python:3.12-slim\n')
        home_b, env_b = self._fake_box(tmp_path / 'b', 'FROM python:3.12-slim\n')
        assert home_a != home_b

        working_a = self._sh(_build_hash_shell_cmd(), env_a, home_a / 'box')
        working_b = self._sh(_build_hash_shell_cmd(), env_b, home_b / 'box')
        assert working_a, 'working-tree hasher produced nothing'
        assert working_a == working_b, (
            'the build hash depends on the home directory, so changing the '
            'login user forces a rebuild of an unchanged image'
        )

        # The at-ref hasher composes the same digests, so it has to move with
        # it -- otherwise every --check would report a spurious rebuild.
        at_ref_a = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env_a, home_a)
        at_ref_b = self._sh(_build_hash_at_ref_shell_cmd('HEAD'), env_b, home_b)
        assert at_ref_a == working_a
        assert at_ref_b == working_b


class TestDockerBuildLineSummary:
    def test_buildkit_run_line(self):
        assert 'pip3 install' in (
            _docker_build_line_summary('#12 [8/20] RUN pip3 install cryptography') or ''
        )

    def test_buildkit_timed_setting_up(self):
        assert 'Setting up' in (
            _docker_build_line_summary('#15 3.2 Setting up nodejs (20.x)') or ''
        )

    def test_ignores_cached_and_blank(self):
        assert _docker_build_line_summary('#5 CACHED') is None
        assert _docker_build_line_summary('') is None
        assert _docker_build_line_summary('   ') is None


class TestGateIgnoresHostCliFacts:
    def test_host_cli_mismatch_never_forces_rebuild(self):
        # A missing/stale host CLI reconciles on the fast path; it must never
        # trigger a container rebuild.
        facts = {
            'LAGER_RUNNING': '1',
            'HOST_CLI_VERSION': '',
            'HOST_VENV_DIR': '0',
        }
        assert _rebuild_gate_verdict(facts, **IN_SYNC) == 'skip'


class TestPullShellScript:
    def test_adds_cli_directory_not_single_file(self):
        script = _pull_shell_script('main', 'origin/main')
        assert 'git sparse-checkout add cli 2>/dev/null || true' in script
        assert 'cli/__init__.py' not in script

    def test_udev_rules_add_stays_strict(self):
        udev_clause = _pull_shell_script('main', 'origin/main').split('modprobe_d')[0]
        assert 'git sparse-checkout add udev_rules; }' in udev_clause
        assert '|| true' not in udev_clause

    def test_checkout_and_reset_use_given_refs(self):
        script = _pull_shell_script('v0.32.5', 'v0.32.5')
        assert 'git checkout -f v0.32.5' in script
        assert 'git reset --hard v0.32.5' in script


# --- Pre-built box image (GHCR) --------------------------------------------


class _R:
    """Stand-in for subprocess.CompletedProcess."""

    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeSSH:
    """Fake for the `run_ssh_command_with_output` closure.

    The real one is defined inside `_update_logic` and cannot be patched,
    which is why `_acquire_box_image` takes the runner as an argument.
    """

    def __init__(self, *, pull=None, inspect=None):
        self.calls = []
        self.pull = _R(0) if pull is None else pull
        self.inspect = _R(0, 'v0.37.2') if inspect is None else inspect

    def __call__(self, cmd, timeout_secs=None):
        self.calls.append(cmd)
        # Order matters: the pull is wrapped in a throwaway-config shell
        # snippet, so match the specific commands before the general one.
        if 'docker image inspect' in cmd:
            if isinstance(self.inspect, BaseException):
                raise self.inspect
            return self.inspect
        if 'docker rmi' in cmd:
            return _R(0)
        if ' pull ' in cmd:
            if isinstance(self.pull, BaseException):
                raise self.pull
            return self.pull
        raise AssertionError(f'unexpected command: {cmd}')

    @property
    def pulled_ref(self):
        return [c for c in self.calls if ' pull ' in c]

    @property
    def discarded(self):
        return [c for c in self.calls if 'docker rmi' in c]


class _FakeResp:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = headers if headers is not None else {}

    def json(self):
        return self._payload


class _FakeHTTP:
    def __init__(self, token=None, manifest=None):
        self.token = token if token is not None else _FakeResp(200, {'token': 't0k'})
        self.manifest = manifest if manifest is not None else _FakeResp(
            200, headers={'Docker-Content-Digest': f'sha256:{"c" * 64}'})
        self.get_calls = []
        self.head_calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.get_calls.append((url, params, headers))
        if isinstance(self.token, BaseException):
            raise self.token
        return self.token

    def head(self, url, headers=None, timeout=None):
        self.head_calls.append((url, headers))
        if isinstance(self.manifest, BaseException):
            raise self.manifest
        return self.manifest


REF = 'ghcr.io/lagerdata/lager-box:v0.37.2'
DIGEST = f'sha256:{"c" * 64}'


class TestBoxImageRef:
    def test_release_tag_maps_to_ghcr(self):
        assert _box_image_ref_for_version('v0.37.2') == REF
        assert _box_image_ref_for_version('0.37.2') == REF

    def test_prerelease_suffix_accepted(self):
        assert _box_image_ref_for_version('v0.37.2-rc1') == (
            'ghcr.io/lagerdata/lager-box:v0.37.2-rc1'
        )

    def test_branches_and_empty_are_not_published(self):
        for bad in ('main', 'staging', 'de/some-branch', '', None):
            assert _box_image_ref_for_version(bad) is None

    def test_matches_resolve_version_ref_on_what_is_a_tag(self):
        # The two must agree: an image may exist only where a tag exists.
        for v in ('v0.37.2', '0.37.2', 'v1.2.3-beta2', 'main', 'de/x', '0.1'):
            checkout, _reset, _fetch = resolve_version_ref(v)
            is_tag = checkout.startswith('v') and checkout[1:2].isdigit()
            assert bool(_box_image_ref_for_version(v)) == is_tag, v


class TestBoxImagePullEnabled:
    # On by default: a pulled update skips the long on-box build and leaves no
    # build cache behind. The env var reads as `lager install` reads it.
    def test_on_by_default(self):
        assert _box_image_pull_enabled(False, env={}) is True

    def test_an_empty_value_is_the_default(self):
        for val in ('', '  '):
            assert _box_image_pull_enabled(False, env={'LAGER_BOX_IMAGE_PULL': val}) is True

    def test_flag_enables(self):
        assert _box_image_pull_enabled(True, env={}) is True
        assert _box_image_pull_enabled(True, env={'LAGER_BOX_IMAGE_PULL': '0'}) is True

    def test_env_enables(self):
        for val in ('1', 'true', 'TRUE', 'yes'):
            assert _box_image_pull_enabled(False, env={'LAGER_BOX_IMAGE_PULL': val})

    def test_any_other_value_turns_it_off(self):
        for val in ('0', 'no', 'maybe'):
            assert not _box_image_pull_enabled(False, env={'LAGER_BOX_IMAGE_PULL': val})

    def test_the_words_install_reads_as_off_are_off_here_too(self):
        # `lager install` turns its pull off for exactly the values that fail
        # to turn this one on. `false` is the spelling that used to mean
        # opposite things in the two commands.
        for val in ('false', 'FALSE', 'off', 'No'):
            assert not _box_image_pull_enabled(False, env={'LAGER_BOX_IMAGE_PULL': val})


class TestUndeterminedExitCode:
    """`--check` has to separate "the box needs an update" from "I could not tell".

    The dry run documents 0 in sync, 1 an update is needed, 2 state unknown.
    But every failure ahead of it exited 1 as well -- an SSH timeout, an
    unanswered probe, a box that is not a checkout, a failed fetch, a box
    another holder locked -- so a CI gate could not tell a stale box from an
    unreachable one without matching on the output text.
    """

    def test_the_dry_run_reports_two(self):
        assert _undetermined_exit_code(True) == 2

    def test_a_normal_run_still_reports_one(self):
        # Outside `--check`, 1 is the code for a failed command and scripts
        # test for it. Widening it there would break them.
        assert _undetermined_exit_code(False) == 1

    @staticmethod
    def _update_logic_ast():
        module = importlib.import_module('cli.commands.utility.update')
        src = inspect.getsource(module)
        tree = ast.parse(src)
        logic = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == '_update_logic'
        )
        return src, logic

    def test_no_failure_ahead_of_the_dry_run_exits_one(self):
        """The invariant, pinned structurally rather than case by case.

        The dry run reports and exits inside its own block, so any bare
        `ctx.exit(1)` ahead of that block is a failure `--check` cannot tell
        apart from "an update is needed". Listing the known sites would go
        stale the moment someone adds a new early return; this cannot.
        """
        src, logic = self._update_logic_ast()
        marker = next(
            i for i, line in enumerate(src.splitlines(), 1)
            if 'Run without --check to apply.' in line
        )
        early = sorted(
            node.lineno for node in ast.walk(logic)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'exit'
            and node.lineno < marker
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == 1
        )
        assert early == [], (
            f'bare ctx.exit(1) ahead of the dry run at line(s) {early}; '
            'use _undetermined_exit_code(check)'
        )

    def test_the_resolver_exit_is_converted_for_the_dry_run(self):
        """A box another holder locked is the one case raised from shared code.

        `_check_box_lock` raises SystemExit(1) inside `resolve_and_validate_box`,
        which every command calls, so it is converted at this call site rather
        than in the resolver -- changing it there would change what `lager
        uart`, `lager python` and the rest exit with.
        """
        _src, logic = self._update_logic_ast()
        wrapped = [
            node for node in ast.walk(logic)
            if isinstance(node, ast.Try)
            and any(
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == 'resolve_and_validate_box'
                for inner in ast.walk(node)
            )
            and any(
                handler.type is not None
                and 'SystemExit' in ast.dump(handler.type)
                for handler in node.handlers
            )
        ]
        assert len(wrapped) == 1, 'the resolver call is not wrapped for --check'


class TestDockerCommandBuilders:
    def test_pull_uses_digest_not_tag(self):
        cmd = _docker_pull_cmd(REF, DIGEST)
        # Pulling the tag would reintroduce the mutable-reference window the
        # digest resolution exists to close.
        assert f'lager-box@{DIGEST}' in cmd
        assert ':v0.37.2' not in cmd

    def test_pull_pins_platform_to_the_box(self):
        cmd = _docker_pull_cmd(REF, DIGEST)
        # Without this an arm64 box silently tags an amd64 image it cannot
        # execute -- a box that is down, not merely slow.
        assert '--platform "linux/$(dpkg --print-architecture 2>/dev/null || uname -m)"' in cmd

    def test_tag_and_untag_quote_refs(self):
        assert _docker_tag_cmd(_digest_ref(REF, DIGEST)).endswith(' lager')
        nasty = _docker_untag_cmd('ghcr.io/x/y:v1;rm -rf /')
        assert "'ghcr.io/x/y:v1;rm -rf /'" in nasty
        assert nasty.count('||') == 1

    def test_pull_uses_a_throwaway_docker_config(self):
        cmd = _docker_pull_cmd(REF, DIGEST)
        # Anonymous by construction. Inheriting the box's ambient ghcr.io
        # credentials makes a PUBLIC image return `denied: denied` when those
        # credentials belong to another org -- observed on a real workstation.
        assert 'mktemp -d' in cmd
        assert '--config "$cfg"' in cmd

    def test_pull_cleans_up_and_preserves_exit_status(self):
        cmd = _docker_pull_cmd(REF, DIGEST)
        # The temp dir must go even when the pull fails, and the caller
        # classifies on the pull's own return code -- not rm's.
        assert 'rc=$?' in cmd
        assert 'rm -rf "$cfg"' in cmd
        assert cmd.rstrip().endswith('exit $rc')
        assert cmd.index('rc=$?') < cmd.index('rm -rf "$cfg"')

    def test_pull_snippet_is_valid_shell(self):
        assert subprocess.run(
            ['bash', '-n', '-c', _docker_pull_cmd(REF, DIGEST)],
        ).returncode == 0

    def test_inspect_reads_the_oci_version_label(self):
        cmd = _docker_inspect_label_cmd(_digest_ref(REF, DIGEST))
        assert 'org.opencontainers.image.version' in cmd
        assert 'docker image inspect --format' in cmd


class TestResolveImageDigest:
    def test_happy_path(self):
        http = _FakeHTTP()
        digest, reason = _resolve_image_digest(REF, http=http)
        assert digest == DIGEST
        assert reason == 'ok'

    def test_requests_anonymous_pull_scope(self):
        http = _FakeHTTP()
        _resolve_image_digest(REF, http=http)
        _url, params, _h = http.get_calls[0]
        # Anonymous on purpose: authenticating as the operator would make a
        # package boxes cannot read look fine in testing.
        assert params['scope'] == 'repository:lagerdata/lager-box:pull'

    def test_accepts_oci_manifest_types(self):
        http = _FakeHTTP()
        _resolve_image_digest(REF, http=http)
        _url, headers = http.head_calls[0]
        assert 'application/vnd.oci.image.manifest.v1+json' in headers['Accept']
        assert headers['Authorization'] == 'Bearer t0k'

    def test_unpublished_tag_is_a_clean_miss(self):
        http = _FakeHTTP(manifest=_FakeResp(404))
        digest, reason = _resolve_image_digest(REF, http=http)
        assert digest is None
        assert reason == 'not published'

    def test_registry_unreachable_is_a_clean_miss(self):
        import requests as _rq
        http = _FakeHTTP(token=_rq.exceptions.ConnectTimeout('boom'))
        digest, reason = _resolve_image_digest(REF, http=http)
        assert digest is None
        assert 'unreachable' in reason

    def test_token_rejection_is_a_clean_miss(self):
        http = _FakeHTTP(token=_FakeResp(403, {}))
        digest, reason = _resolve_image_digest(REF, http=http)
        assert digest is None
        assert '403' in reason

    def test_missing_content_digest_header_is_a_miss(self):
        http = _FakeHTTP(manifest=_FakeResp(200, headers={}))
        digest, reason = _resolve_image_digest(REF, http=http)
        assert digest is None
        assert 'no content digest' in reason

    def test_uses_short_timeouts(self):
        # A black-holed ghcr.io must not cost the update minutes before it
        # falls back to the build that always worked.
        http = _FakeHTTP()
        _resolve_image_digest(REF, http=http)
        assert max(_REGISTRY_TIMEOUT) <= 10


class TestAcquireBoxImage:
    def test_happy_path_reports_ok(self):
        ssh = _FakeSSH()
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is True
        assert res.digest == DIGEST

    def test_does_not_tag_lager(self):
        # Tagging happens only after the containers are stopped; if this
        # function tagged, a failure downstream would have already replaced
        # the image a running box depends on.
        ssh = _FakeSSH()
        _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                           expect_version='v0.37.2')
        assert not any('docker tag' in c for c in ssh.calls)

    def test_version_label_mismatch_is_rejected_and_discarded(self):
        ssh = _FakeSSH(inspect=_R(0, 'v0.36.0'))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert 'claims v0.36.0' in res.reason
        assert ssh.discarded, 'a rejected ~1 GB image must not be left on the box'

    def test_unlabelled_image_is_rejected(self):
        # Images published before the labelling workflow landed carry no
        # provenance at all; no evidence is not good evidence.
        for out in ('', '<no value>'):
            ssh = _FakeSSH(inspect=_R(0, out))
            res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                     expect_version='v0.37.2')
            assert res.ok is False
            assert 'no version label' in res.reason
            assert ssh.discarded

    def test_pull_timeout_is_a_miss_not_a_crash(self):
        # subprocess.run RAISES on timeout rather than returning.
        ssh = _FakeSSH(pull=subprocess.TimeoutExpired(cmd='docker pull', timeout=300))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert 'exceeded' in res.reason

    def test_manifest_unknown_is_a_miss(self):
        ssh = _FakeSSH(pull=_R(1, stderr='manifest unknown'))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert res.reason == 'not published'

    def test_wrong_architecture_is_a_miss(self):
        ssh = _FakeSSH(pull=_R(1, stderr='image ... does not match the specified platform'))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert 'architecture' in res.reason

    def test_auth_failure_is_a_miss(self):
        ssh = _FakeSSH(pull=_R(1, stderr='denied: denied'))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert 'denied access' in res.reason

    def test_disk_full_is_a_miss(self):
        ssh = _FakeSSH(pull=_R(1, stderr='write /var/lib/docker: no space left on device'))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert 'no space left' in res.reason

    def test_unreachable_registry_from_the_box_is_a_miss(self):
        ssh = _FakeSSH(pull=_R(1, stderr='dial tcp: lookup ghcr.io: no such host'))
        res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                 expect_version='v0.37.2')
        assert res.ok is False
        assert 'cannot reach the registry' in res.reason

    def test_every_failure_mode_falls_back_rather_than_raising(self):
        failures = [
            _R(1, stderr='manifest unknown'),
            _R(1, stderr='denied'),
            _R(1, stderr='no space left on device'),
            _R(125, stderr='something nobody has seen before'),
            subprocess.TimeoutExpired(cmd='docker pull', timeout=1),
            subprocess.SubprocessError('transport died'),
        ]
        for f in failures:
            ssh = _FakeSSH(pull=f)
            res = _acquire_box_image(ssh, image_ref=REF, digest=DIGEST,
                                     expect_version='v0.37.2')
            assert res.ok is False and res.reason


class TestPullMissReporting:
    def test_config_problems_are_actionable(self):
        for reason in ('registry denied access (is the package still public?)',
                       'image carries no version label',
                       'image claims v0.1.0, expected v0.37.2'):
            assert _pull_miss_is_actionable(reason)

    def test_benign_misses_stay_quiet(self):
        # These are self-correcting and would otherwise fire on every update
        # at a restricted site until people learned to ignore the message.
        for reason in ('not published',
                       'box cannot reach the registry',
                       'registry unreachable (ConnectTimeout)',
                       'pull exceeded 300s'):
            assert not _pull_miss_is_actionable(reason)


class TestHostPackagesStep:
    """Step 7c. A no-op when the probe says everything is there; otherwise one
    BatchMode install that never fails the update."""

    def _step(self, facts, answers=()):
        from cli.commands.utility.update import _host_packages_step
        calls = []
        answers = list(answers)

        def runner(_ip, cmd):
            calls.append(cmd)
            return answers.pop(0) if answers else (0, '', '')

        return _host_packages_step(facts, 'benchtest@192.0.2.4', 'benchtest', runner), calls

    def test_present_is_ok_with_no_round_trip(self):
        (status, _color, warning), calls = self._step(
            {'HOST_PKGS_MISSING': '', 'HOST_SVCS_DISABLED': ''})
        assert status == 'OK'
        assert warning is None
        assert calls == []

    def test_an_old_probe_is_skipped_not_installed(self):
        (status, _color, warning), calls = self._step({})
        assert status.startswith('SKIPPED')
        assert warning is None
        assert calls == []

    def test_missing_bluez_is_installed(self):
        (status, color, warning), calls = self._step(
            {'HOST_PKGS_MISSING': 'bluez', 'HOST_SVCS_DISABLED': 'bluetooth'})
        assert status.startswith('OK') and color == 'green'
        assert warning is None
        assert 'apt-get install -y --no-install-recommends bluez' in calls[0]
        assert all('sudo ' not in c.replace('sudo -n', '') for c in calls)

    def test_no_grant_warns_with_the_manual_command(self):
        (status, _color, warning), _calls = self._step(
            {'HOST_PKGS_MISSING': 'bluez', 'HOST_SVCS_DISABLED': 'bluetooth'},
            answers=[(1, '', 'sudo: a password is required')])
        assert status == 'FAILED'
        assert 'benchtest@192.0.2.4' in warning
        assert warning.endswith(
            'sudo apt-get install -y bluez && sudo systemctl enable --now bluetooth')


class TestHostCaStep:
    """Step 2d. Upgrades the host's ca-certificates on every update and never
    fails the update."""

    def _step(self, answers=()):
        from cli.commands.utility.update import _host_ca_step
        calls = []
        answers = list(answers)

        def runner(_ip, cmd):
            calls.append(cmd)
            return answers.pop(0) if answers else (0, '', '')

        return _host_ca_step('benchtest@192.0.2.4', 'benchtest', runner), calls

    def test_an_upgrade_names_both_versions(self):
        (status, color, warning), calls = self._step(answers=[(
            0, 'LAGER_CA_BEFORE=20240203\nLAGER_CA_AFTER=20260816ubuntu0.24.04.1\n', '')])
        assert status == 'OK (ca-certificates 20240203 -> 20260816ubuntu0.24.04.1)'
        assert color == 'green'
        assert warning is None
        assert len(calls) == 1

    def test_no_grant_warns_with_the_manual_command(self):
        (status, _color, warning), _calls = self._step(
            answers=[(1, '', 'sudo: a password is required')])
        assert status == 'FAILED'
        assert 'benchtest@192.0.2.4' in warning
        assert warning.endswith(
            'sudo apt-get update && sudo apt-get install -y --only-upgrade ca-certificates')


class TestUsb202Option:
    """USB-202 support is opt-in per box (see box.Dockerfile)."""

    def test_probe_reports_the_marker(self):
        script = _probe_shell_script()
        assert '[ -f /etc/lager/with_usb202 ]' in script
        assert 'LAGER_PROBE_WITH_USB202=1' in script and 'LAGER_PROBE_WITH_USB202=0' in script

    def test_build_passes_the_choice_and_start_records_it(self):
        import sys
        src = open(sys.modules[_probe_shell_script.__module__].__file__, encoding='utf-8').read()
        assert "f'--build-arg LAGER_USB202={\"1\" if usb202_on else \"0\"} '" in src
        assert "' --with-usb202' if with_usb202 else ' --without-usb202'" in src
        # A box with it on never takes the pre-built image, which lacks it.
        assert 'if image_ref and usb202_on:' in src

    @pytest.mark.parametrize('facts, flag, on, change, flag_out', [
        ({}, None, False, False, None),
        ({'WITH_USB202': '1', 'IMAGE_USB202': '1'}, None, True, False, None),
        ({'WITH_USB202': '1', 'IMAGE_USB202': '0'}, None, True, True, None),
        ({'WITH_USB202': '1', 'IMAGE_USB202': 'none'}, None, True, True, None),
        ({'WITH_USB202': '1'}, None, True, False, None),
        ({'WITH_USB202': '0', 'IMAGE_USB202': '1'}, None, False, False, None),
        ({'USB202_IN_USE': '1'}, None, True, True, True),
        ({'USB202_IN_USE': '1'}, False, False, False, False),
        ({}, True, True, True, True),
        ({'WITH_USB202': '1', 'IMAGE_USB202': '1'}, False, False, True, False),
    ], ids=['off', 'on-and-in-image', 'marker-on-image-without',
            'marker-on-image-unlabelled', 'marker-on-image-unknown',
            'off-image-with-is-harmless', 'in-use-detected', 'in-use-but-flag-off',
            'flag-on', 'flag-off'])
    def test_the_marker_is_checked_against_the_image(self, facts, flag, on, change, flag_out):
        # A box turned on, then rebuilt by an older CLI, kept the marker but
        # lost the library; --check said in sync. The image label says what
        # the box has, so a mismatch rebuilds.
        st = _usb202_state(facts, flag)
        assert (st.on, st.change, st.flag) == (on, change, flag_out)

    def test_a_usb202_only_change_rebuilds_even_in_sync(self):
        facts = {'LAGER_RUNNING': '1'}
        assert _rebuild_gate_verdict(
            facts, git_sync_confirmed=True, needs_pull=False, needs_flatten=False,
            hash_mismatch=False, force=False, usb202_change=True) == 'rebuild'

    def test_the_probe_reports_the_image_label_and_detection(self, tmp_path):
        # Run the probe's own lines against a fake docker and fake box paths.
        import os, stat, subprocess
        script = _probe_shell_script()
        start = script.index('# A box with neither USB-202 marker never chose')
        snippet = script[start:]  # the probe ends with these lines
        etc = tmp_path / 'etc'; etc.mkdir()
        sysfs = tmp_path / 'usb' / '1-1'; sysfs.mkdir(parents=True)
        (sysfs / 'idVendor').write_text('09db\n')
        snippet = (snippet.replace('/etc/lager/', f'{etc}/')
                   .replace('/sys/bus/usb/devices', str(tmp_path / 'usb')))
        docker = tmp_path / 'docker'
        docker.write_text(
            '#!/bin/sh\n'
            'case "$*" in\n'
            '  "inspect --format {{.Image}} lager") echo sha256:' + 'b' * 64 + ' ;;\n'
            '  *lager.usb202*) echo "${LBL}" ;;\n'
            '  *org.opencontainers.image.version*) echo "${VER}" ;;\n'
            'esac\n')
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)

        def facts(**env):
            out = subprocess.run(['sh', '-c', snippet], capture_output=True, text=True,
                                 env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
                                      **env})
            return _parse_probe_output(out.stdout)

        f = facts(LBL='<no value>', VER='<no value>')
        assert f['USB202_IN_USE'] == '1'
        assert f['IMAGE_USB202'] == 'none'
        assert f['IMAGE_ID'] == 'sha256:' + 'b' * 64
        assert f['IMAGE_PUBLISHED'] == '0'
        f = facts(LBL='1', VER='v0.70.0')
        assert (f['IMAGE_USB202'], f['IMAGE_PUBLISHED']) == ('1', '1')
        # An opt-out stops the detection.
        (etc / 'without_usb202').write_text('')
        assert 'USB202_IN_USE' not in facts(LBL='0', VER='')

    def test_cleanup_removes_only_the_replaced_lager_image(self):
        old = 'sha256:' + 'b' * 64
        cmd = _image_cleanup_cmd(old)
        assert f'_old={old}' in cmd and 'docker rmi "$_old"' in cmd
        assert '[ "$_old" != "$_new" ]' in cmd
        assert 'docker image prune -f --filter label=lager.box=1' in cmd
        assert ' -a' not in cmd and 'rmi -f' not in cmd
        # No ID, or one that is not an image ID: the sweep of lager's own
        # dangling images only (see test_image_cleanup).
        from cli.commands.utility.update import _LAGER_IMAGE_SWEEP
        for odd in ('', 'lager; rm -rf /', 'sha256:short'):
            assert _image_cleanup_cmd(odd) == _LAGER_IMAGE_SWEEP

    def test_the_cleanup_command_keeps_the_live_image(self, tmp_path):
        import os, stat, subprocess
        old = 'sha256:' + 'b' * 64
        log = tmp_path / 'log'
        docker = tmp_path / 'docker'
        docker.write_text('#!/bin/sh\necho "$*" >> "$LOG"\n'
                          'case "$*" in "image inspect"*) echo "$NEW" ;; esac\n')
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        env = {**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'LOG': str(log)}
        subprocess.run(['sh', '-c', _image_cleanup_cmd(old)], env={**env, 'NEW': old}, check=True)
        assert f'rmi {old}' not in log.read_text()
        subprocess.run(['sh', '-c', _image_cleanup_cmd(old)],
                       env={**env, 'NEW': 'sha256:' + 'c' * 64}, check=True)
        assert f'rmi {old}' in log.read_text()

    @pytest.mark.parametrize('pulled, published, clears', [
        (True, '0', True), (True, '1', False), (True, None, False), (False, '0', False),
    ])
    def test_the_build_cache_is_cleared_only_after_building_lager(self, pulled, published, clears):
        # BuildKit's prune is host-wide; it runs only when the image replaced
        # was built on this box, which is lager's cache.
        facts = {} if published is None else {'IMAGE_PUBLISHED': published}
        assert _should_clear_build_cache(object() if pulled else None, facts) is clears

    def test_a_slow_cleanup_never_raises_past_a_good_update(self):
        import sys
        src = open(sys.modules[_probe_shell_script.__module__].__file__, encoding='utf-8').read()
        start = src.index('    def _clean_up_images():')
        body = src[start:src.index('    # Step 10:', start)]
        assert body.count('except subprocess.TimeoutExpired:') == 2
        assert 'if _should_clear_build_cache(pulled, facts):' in body

    @pytest.mark.parametrize('args, message', [
        (['--with-usb202', '--without-usb202'], 'mutually exclusive'),
        (['--pull', '--with-usb202'], 'leaves the USB-202 library out'),
    ])
    def test_conflicting_flags_are_refused(self, args, message):
        from click.testing import CliRunner
        from cli.commands.utility.update import update
        result = CliRunner().invoke(update, ['--box', 'X', *args])
        assert result.exit_code == 2
        assert message in result.output


class TestFormatDuration:
    @pytest.mark.parametrize('seconds, text', [
        (0, '0s'), (59.9, '59s'), (60, '1m 00s'), (192, '3m 12s'), (3725, '1h 02m 05s'),
    ])
    def test_formats(self, seconds, text):
        assert _format_duration(seconds) == text


class TestResolveOnTheBox:
    """When this machine cannot reach ghcr.io, the box is asked instead.

    Seen on a client network: the laptop's TLS-inspected office traffic failed
    with SSLError while every box reached ghcr.io directly."""

    DIGEST = 'sha256:' + 'c' * 64

    class _Res:
        def __init__(self, stdout):
            self.stdout = stdout
            self.returncode = 0

    def test_returns_the_digest_the_box_prints(self):
        calls = []
        def runner(cmd, timeout_secs=None):
            calls.append(cmd)
            return self._Res(self.DIGEST + '\n')
        digest, why = _resolve_image_digest_on_box(runner, 'ghcr.io/lagerdata/lager-box:v0.70.0')
        assert (digest, why) == (self.DIGEST, 'ok')
        assert 'manifests/v0.70.0' in calls[0]

    @pytest.mark.parametrize('stdout', ['', 'sha256:abc', 'garbage', 'sha256:' + 'C' * 64])
    def test_anything_but_a_digest_is_a_miss(self, stdout):
        digest, why = _resolve_image_digest_on_box(
            lambda cmd, timeout_secs=None: self._Res(stdout), 'ghcr.io/lagerdata/lager-box:v0.70.0')
        assert digest is None and 'could not resolve' in why

    def test_a_failed_ssh_is_a_miss_not_a_crash(self):
        import subprocess
        def runner(cmd, timeout_secs=None):
            raise subprocess.TimeoutExpired(cmd, 30)
        digest, why = _resolve_image_digest_on_box(runner, 'ghcr.io/lagerdata/lager-box:v0.70.0')
        assert digest is None and 'TimeoutExpired' in why

    def test_the_command_runs_in_a_shell_and_prints_the_header_value(self, tmp_path):
        # A fake curl: the token call answers JSON, the HEAD answers headers.
        import os, stat, subprocess
        curl = tmp_path / 'curl'
        curl.write_text(
            '#!/bin/sh\n'
            'case "$*" in *token*) echo \'{"token":"t0k"}\' ;;\n'
            f'*manifests*) printf \'HTTP/2 200\\r\\ndocker-content-digest: {self.DIGEST}\\r\\n\\r\\n\' ;; esac\n')
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        out = subprocess.run(
            ['bash', '-c', _resolve_image_digest_on_box_cmd('ghcr.io/lagerdata/lager-box:v0.70.0')],
            env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}'},
            capture_output=True, text=True, check=True)
        assert out.stdout.strip() == self.DIGEST

    def test_only_an_unreachable_registry_asks_the_box(self):
        import sys
        src = open(sys.modules[_probe_shell_script.__module__].__file__, encoding='utf-8').read()
        assert "if not _digest and _why.startswith('registry unreachable'):" in src


class TestPulledUpdateDowntime:
    """No update deletes an image while the box is down, and a build happens
    while the box still serves."""

    @staticmethod
    def _src():
        import sys
        return open(sys.modules[_probe_shell_script.__module__].__file__, encoding='utf-8').read()

    def test_the_old_image_is_not_deleted_while_the_box_is_down(self):
        # Deleting ~5 GB cost ~4 s of downtime; the tag moves instead. On the
        # build path it would also delete the image just built.
        src = self._src()
        assert 'docker rmi lager' not in src

    def test_every_update_cleans_up_after_the_box_is_verified(self):
        src = self._src()
        verify = src.index("log('Verifying...', nl=False)")
        start = src.index("log('Starting lager container...', nl=False)")
        calls = [i for i in range(len(src)) if src.startswith('    _clean_up_images()\n', i)]
        assert len(calls) == 1 and start < verify < calls[0]

    def test_the_image_is_built_while_the_box_still_serves(self):
        # A build after the stop was the box down for the whole build, and a
        # CLI that died mid-build (a laptop that slept) left it with no
        # container at all. The build now comes before the lock and the stop,
        # where the pull is.
        src = self._src()
        build = src.index("'DOCKER_BUILDKIT=1 docker build '")
        assert src.index('_box_image_ref_for_version(target_version)') < build
        assert build < src.index('_release_update_lock = auto_lock_acquire_for_command(')
        assert build < src.index("'docker stop lager pigpio")
        assert src.count("'DOCKER_BUILDKIT=1 docker build '") == 1

    def test_a_failed_build_stops_nothing(self):
        src = self._src()
        build = src.index("'DOCKER_BUILDKIT=1 docker build '")
        failure = src[build:src.index('_release_update_lock = auto_lock_acquire_for_command(')]
        assert 'Nothing was stopped' in failure
        assert 'start_box.sh' not in failure  # nothing to restart
