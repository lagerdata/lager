# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
start_box.sh reclaims the images an image change leaves behind.

Building or pulling a new `lager` image leaves the previous one untagged and
used by no container. Boxes updated by a caller that never pruned afterwards
were found carrying a dozen and more such images (~5 GB each), until the disk
filled.

The block runs here verbatim, extracted by its BEGIN/END sentinels, against a
fake `docker` on PATH that records its calls. What is pinned:
  * it removes the image this run replaced, by the ID read before the run,
    and only once `lager` names a different image (removing the live ID
    would untag it);
  * it prunes only dangling images carrying the `lager.box` label, since
    Docker is shared with whatever else runs on the box, and removes the
    legacy multi-container images -- never with `-a` or `rmi -f`, which would
    delete the current image's layers or an image in use;
  * it leaves the build cache alone, which keeps the next update fast;
  * it exits 0 and attempts every line even when docker fails;
  * it runs after the new container starts, never before.
"""

import os
import stat
import subprocess
import tempfile
import textwrap
import unittest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
_START_BOX = os.path.join(_REPO, 'box', 'start_box.sh')
_TOPIC = 'image cleanup'

_OLD = 'sha256:' + 'b' * 64
_NEW = 'sha256:' + 'c' * 64

_EXPECTED_CALLS = [
    'image inspect --format {{.Id}} lager',
    'image prune -f --filter label=lager.box=1',
    'rmi lagerdata/controller',
    'rmi lagerdata/gatewaypy3',
    'rmi lagerdata/rtc',
]


def _read():
    with open(_START_BOX, encoding='utf-8') as f:
        return f.read()


def _extract():
    """Return the shell between the BEGIN/END sentinels naming the cleanup."""
    begin, end = f"# --- BEGIN {_TOPIC}", f"# --- END {_TOPIC}"
    body, inside, seen = [], False, False
    for line in _read().splitlines():
        if line.startswith(begin):
            inside, seen = True, True
            continue
        if line.startswith(end):
            inside = False
            continue
        if inside:
            body.append(line)
    assert seen, f"sentinel {begin!r} not found in {_START_BOX}"
    assert body, f"no shell extracted for {_TOPIC!r}"
    return "\n".join(body)


# Records every call; FAKE_DOCKER_RC is the exit status of every call.
_FAKE_DOCKER = textwrap.dedent("""\
    #!/bin/bash
    echo "$*" >> "$FAKE_DOCKER_LOG"
    echo "fake docker noise" >&2
    if [ "$1 $2" = "image inspect" ] && [ "${FAKE_DOCKER_RC:-0}" = 0 ]; then
        printf '%s\n' "${FAKE_LAGER_ID:-}"
    fi
    exit "${FAKE_DOCKER_RC:-0}"
""")


class ImageCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bin_dir = os.path.join(self.tmp.name, 'bin')
        os.makedirs(bin_dir)
        docker = os.path.join(bin_dir, 'docker')
        with open(docker, 'w', encoding='utf-8') as f:
            f.write(_FAKE_DOCKER)
        os.chmod(docker, os.stat(docker).st_mode | stat.S_IEXEC)
        self.bin_dir = bin_dir
        self.log = os.path.join(self.tmp.name, 'calls.log')

    def _run(self, rc=0, with_timeout=True, replaced='', current=_NEW):
        path = self.bin_dir if not with_timeout else f"{self.bin_dir}:{os.environ['PATH']}"
        env = {
            'PATH': path,
            'FAKE_DOCKER_LOG': self.log,
            'FAKE_DOCKER_RC': str(rc),
            'FAKE_LAGER_ID': current,
            'REPLACED_IMAGE': replaced,
        }
        # `set -e`, as start_box.sh runs it, so a failure that escaped the
        # block would end the script before the marker.
        script = f"set -e\n{_extract()}\necho AFTER\n"
        return subprocess.run(
            ['/bin/bash', '-c', script], env=env, capture_output=True, text=True, check=False,
        )

    def _calls(self):
        with open(self.log, encoding='utf-8') as f:
            return f.read().splitlines()

    def test_reclaims_dangling_and_legacy_images(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._calls(), _EXPECTED_CALLS)

    def test_runs_every_line_and_carries_on_when_docker_fails(self):
        result = self._run(rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('AFTER', result.stdout)
        self.assertEqual(self._calls(), _EXPECTED_CALLS)
        self.assertNotIn('fake docker noise', result.stderr)

    def test_runs_without_coreutils_timeout(self):
        # PATH holds only the fake docker: no `timeout`, and the lines must
        # still run unbounded rather than fail with 127.
        result = self._run(with_timeout=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._calls(), _EXPECTED_CALLS)

    def test_removes_the_replaced_image_by_id(self):
        result = self._run(replaced=_OLD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._calls(), _EXPECTED_CALLS[:1] + [f'rmi {_OLD}'] + _EXPECTED_CALLS[1:])

    def test_never_removes_the_image_lager_still_names(self):
        # A cached build that changed nothing keeps the same ID; `rmi` of it
        # would untag the image the new container runs.
        self._run(replaced=_NEW, current=_NEW)
        self.assertNotIn(f'rmi {_NEW}', self._calls())

    def test_removes_nothing_by_id_when_lager_is_missing_or_the_id_is_odd(self):
        self._run(replaced=_OLD, current='')
        self.assertNotIn(f'rmi {_OLD}', self._calls())
        os.remove(self.log)
        self._run(replaced='lager; touch INJECTED')
        self.assertEqual(self._calls(), _EXPECTED_CALLS)

    def test_the_replaced_image_is_read_before_the_image_changes(self):
        text = _read()
        read = text.index('REPLACED_IMAGE="${LAGER_REPLACED_IMAGE:-$(docker image inspect')
        self.assertLess(read, text.index('# 1. Obtain the Lager box container image'))

    def test_prunes_only_lager_images(self):
        code = [line.split('#', 1)[0] for line in _extract().splitlines()]
        prunes = [c for c in code if 'image prune' in c]
        self.assertEqual(len(prunes), 1)
        self.assertIn('--filter label=lager.box=1', prunes[0])
        with open(os.path.join(_REPO, 'box', 'lager', 'docker', 'box.Dockerfile'),
                  encoding='utf-8') as f:
            self.assertRegex(f.read(), r'(?m)^LABEL lager\.box="1"')

    def test_leaves_the_build_cache_alone(self):
        code = '\n'.join(line.split('#', 1)[0] for line in _extract().splitlines())
        self.assertNotIn('builder prune', code)

    def test_never_removes_everything_or_forces_an_image_in_use(self):
        block = _extract()
        for line in block.splitlines():
            code = line.split('#', 1)[0]
            if 'prune' in code:
                self.assertNotRegex(code, r'\s-a', line)
            if 'rmi' in code:
                self.assertNotIn('-f', code.split('rmi', 1)[1].split('>')[0], line)

    def test_runs_after_the_new_container_starts(self):
        text = _read()
        started = text.index('echo "Lager Box container started"')
        self.assertGreater(text.index(f"# --- BEGIN {_TOPIC}"), started)
        self.assertGreater(started, text.index('docker run -d \\'))


if __name__ == '__main__':
    unittest.main()
