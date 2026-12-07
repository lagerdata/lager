# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""What zip_dir puts in the upload besides leaving venvs out.

`lager python` and `lager drivers install` pass a size cap and rely on
SizeLimitExceeded to refuse an upload that is too large, before it is sent to
the box. The cap counts the main directory and every included directory
together, and a total exactly at the cap is still accepted. Compiled `.pyc`
files are left out, and each file keeps its Unix mode so a script stays
executable on the box.
"""

from __future__ import annotations

import io
import os
import stat
import zipfile

import pytest

from cli.core.utils import SizeLimitExceeded, zip_dir


def _zip(buf):
    return zipfile.ZipFile(io.BytesIO(bytes(buf)))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_bytes(b"a" * 60)
    (root / "lib.py").write_bytes(b"b" * 40)
    return root


@pytest.fixture
def extra(tmp_path):
    inc = tmp_path / "inc"
    inc.mkdir()
    (inc / "helper.py").write_bytes(b"c" * 30)
    return inc


def test_a_total_over_the_cap_is_refused(project):
    with pytest.raises(SizeLimitExceeded):
        zip_dir(str(project), [], max_content_size=99)


def test_a_total_exactly_at_the_cap_is_accepted(project):
    names = set(_zip(zip_dir(str(project), [], max_content_size=100)).namelist())
    assert names == {"main.py", "lib.py"}


def test_included_directories_count_toward_the_same_cap(project, extra):
    # Each part alone fits; together they do not.
    with pytest.raises(SizeLimitExceeded):
        zip_dir(str(project), [], max_content_size=129,
                include_dirs={"dtest": str(extra)})
    names = set(_zip(zip_dir(str(project), [], max_content_size=130,
                             include_dirs={"dtest": str(extra)})).namelist())
    assert names == {"main.py", "lib.py", "dtest/helper.py"}


def test_pyc_files_are_left_out(project, extra):
    (project / "__pycache__").mkdir()
    (project / "__pycache__" / "main.cpython-312.pyc").write_bytes(b"\0" * 8)
    (project / "stale.pyc").write_bytes(b"\0" * 8)
    (extra / "helper.pyc").write_bytes(b"\0" * 8)
    names = set(_zip(zip_dir(str(project), [],
                             include_dirs={"dtest": str(extra)})).namelist())
    assert not any(n.endswith(".pyc") for n in names), names
    assert {"main.py", "lib.py", "dtest/helper.py"} <= names


def test_an_executable_keeps_its_mode(project, extra):
    script = project / "run.sh"
    script.write_text("#!/bin/sh\n")
    os.chmod(script, 0o755)
    os.chmod(extra / "helper.py", 0o750)
    archive = _zip(zip_dir(str(project), [], include_dirs={"dtest": str(extra)}))
    for name, mode in (("run.sh", 0o755), ("dtest/helper.py", 0o750),
                       ("main.py", None)):
        info = archive.getinfo(name)
        got = info.external_attr >> 16
        assert stat.S_ISREG(got), (name, oct(got))
        if mode is not None:
            assert stat.S_IMODE(got) == mode, (name, oct(got))
        else:
            assert not stat.S_IMODE(got) & stat.S_IXUSR, (name, oct(got))
