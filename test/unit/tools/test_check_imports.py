# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for tools/check_imports.py.

Runs the script against a throwaway package on PYTHONPATH (with
--allow-source, since it is not an installed artifact) and checks that
every kind of import-time failure is reconciled against the baseline.
"""

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "tools" / "check_imports.py"


def _make_pkg(root: Path) -> None:
    pkg = root / "fakepkg"
    (pkg / "ok").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "ok" / "__init__.py").write_text("")
    (pkg / "ok" / "mod.py").write_text("")
    (pkg / "missing_dep.py").write_text("import no_such_module_anywhere\n")
    # A subpackage whose __init__ raises something other than ImportError.
    (pkg / "broken").mkdir()
    (pkg / "broken" / "__init__.py").write_text("raise RuntimeError('boom')\n")
    (pkg / "broken" / "inner.py").write_text("")


def _run(tmp_path: Path, baseline_lines):
    _make_pkg(tmp_path)
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("\n".join(baseline_lines) + "\n")
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--package", "fakepkg",
         "--baseline", str(baseline), "--allow-source"],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
    )


def test_non_importerror_in_subpackage_is_reconciled(tmp_path):
    result = _run(tmp_path, ["fakepkg.missing_dep", "fakepkg.broken"])
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert "All import failures reconciled" in result.stdout


def test_non_importerror_in_subpackage_outside_baseline_fails(tmp_path):
    result = _run(tmp_path, ["fakepkg.missing_dep"])
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 1
    assert "BAD new import failure: fakepkg.broken" in result.stdout
    assert "RuntimeError: boom" in result.stdout


def test_subpackage_exiting_at_import_does_not_end_the_check(tmp_path):
    # pkgutil.walk_packages routes only Exception subclasses to onerror, so a
    # SystemExit raised by a subpackage __init__ ended the whole walk with
    # that exit status: `raise SystemExit(0)` passed the check green with no
    # reconciliation done at all.
    exiting = tmp_path / "fakepkg" / "exits"
    exiting.mkdir(parents=True)
    (exiting / "__init__.py").write_text("raise SystemExit(0)\n")
    (exiting / "inner.py").write_text("")
    result = _run(tmp_path, ["fakepkg.missing_dep"])
    assert result.returncode == 1, result.stdout + result.stderr
    assert "BAD new import failure: fakepkg.broken" in result.stdout
    assert "BAD new import failure: fakepkg.exits" in result.stdout
    assert "SystemExit: 0" in result.stdout
