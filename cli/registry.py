# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The project's registry, ``lager.yaml``: what each bench and DUT UID stands for.

    benches:
      3f9a1c0b77e2: {path: benches/motor-bench, rev: 4f2a91c}
    duts:
      77aa01c3d2e4: {path: hardware/board-x, rev: 9e07d55}

Each UID is one bench or DUT type at one revision: ``path`` is its folder in
the repository and ``rev`` (required) the commit or tag it is pinned to. The
folder is read as it was at that revision, so a later rename does not break
an older entry. A UID appears once in the whole file.

The registry is found by walking up from the current folder to the top of
the git repository, never past it. By default it is read from the main
branch as last fetched (``origin/HEAD``, else ``origin/main``, ``main``,
``master``), so an agent working on an old branch still sees the current
benches; ``working_copy`` reads the file on disk instead. Nothing here
fetches, checks out or changes the working copy.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import yaml

from .errors import LagerError

FILE_NAME = "lager.yaml"
KINDS = ("benches", "duts")
_UID_RE = re.compile(r"^[0-9a-f]{12}$")
_ALTIUM_SUFFIXES = (".schdoc", ".pcbdoc", ".prjpcb")


# --------------------------------------------------------------------------- #
# git                                                                          #
# --------------------------------------------------------------------------- #

def _git(root: str, *args: str, check: bool = True, binary: bool = False):
    try:
        proc = subprocess.run(["git", *args], cwd=root, capture_output=True,
                              text=not binary, timeout=60)
    except FileNotFoundError:
        raise LagerError("git is not installed; Lager reads the registry with it.")
    if check and proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(
            "utf-8", "replace")
        raise LagerError(f"git {' '.join(args)} failed: {err.strip()}")
    return proc


def repo_root(start: str) -> Optional[str]:
    proc = _git(start, "rev-parse", "--show-toplevel", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def find_registry(start: Optional[str] = None) -> Optional[tuple]:
    """``(repo root, registry path relative to it)``, or None when there is none."""
    start = os.path.abspath(start or os.getcwd())
    root = repo_root(start)
    if root is None:
        return None
    root = os.path.realpath(root)
    here = os.path.realpath(start)
    while True:
        if os.path.isfile(os.path.join(here, FILE_NAME)):
            return root, os.path.relpath(os.path.join(here, FILE_NAME), root)
        if here == root or os.path.dirname(here) == here:
            break
        here = os.path.dirname(here)
    # Not beside us: the registry may still be on the main branch only.
    return root, FILE_NAME


def main_ref(root: str) -> Optional[str]:
    """The main branch as last fetched, or the local one; None if none is found."""
    proc = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().replace("refs/remotes/", "", 1)
    for ref in ("origin/main", "origin/master", "main", "master"):
        if _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}",
                check=False).returncode == 0:
            return ref
    return None


def commit_of(root: str, ref: str) -> Optional[str]:
    proc = _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def path_exists(root: str, rev: str, path: str) -> bool:
    return _git(root, "cat-file", "-e", f"{rev}:{path}", check=False).returncode == 0


def read_at(root: str, rev: str, path: str) -> bytes:
    """A file's bytes at *rev*. Raises FileNotFoundError when it is not there."""
    proc = _git(root, "show", f"{rev}:{path}", check=False, binary=True)
    if proc.returncode != 0:
        raise FileNotFoundError(f"{path} at {rev}")
    return proc.stdout


def files_at(root: str, rev: str, path: str) -> List[str]:
    proc = _git(root, "ls-tree", "-r", "--name-only", rev, "--", path, check=False)
    return [line for line in proc.stdout.splitlines() if line] if proc.returncode == 0 else []


def export_folder(root: str, rev: str, path: str, dest: str) -> str:
    """Write *path* as it was at *rev* under *dest*; returns the folder written."""
    import io
    import tarfile
    proc = _git(root, "archive", "--format=tar", rev, "--", path, binary=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        for member in tar.getmembers():
            if member.issym() or member.islnk() or member.name.startswith(("/", "..")) \
                    or "/../" in f"/{member.name}/":
                raise LagerError(f"refusing to export {member.name}: not a plain file "
                                 f"inside {path}")
        try:
            tar.extractall(dest, filter="data")  # members checked above too
        except TypeError:  # a Python without extraction filters
            tar.extractall(dest)
    return os.path.join(dest, path)


# --------------------------------------------------------------------------- #
# The file                                                                     #
# --------------------------------------------------------------------------- #

class _NoDuplicates(yaml.BaseLoader):
    """Every value as text (a UID such as ``012345678901`` must not become a
    number), and duplicate keys recorded instead of silently dropped."""


def _construct_mapping(loader, node, deep=False):
    seen: Dict = {}
    for key_node, _value in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            loader.duplicates.append((str(key), seen[key], key_node.start_mark.line + 1))
        else:
            seen[key] = key_node.start_mark.line + 1
    return yaml.BaseLoader.construct_mapping(loader, node, deep)


_NoDuplicates.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                              _construct_mapping)


@dataclass
class Entry:
    uid: str
    kind: str          # "benches" or "duts"
    path: str
    rev: str
    line: int = 0

    @property
    def what(self) -> str:
        return "bench" if self.kind == "benches" else "DUT"


@dataclass
class Registry:
    root: str
    file: str                  # path relative to root
    ref: Optional[str]         # None: read from the working copy
    commit: Optional[str]
    entries: Dict[str, Entry] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)

    @property
    def source(self) -> str:
        if self.ref is None:
            return "working copy"
        return f"{self.ref} @ {self.commit[:7] if self.commit else '?'}"

    def lookup(self, uid: Optional[str], kind: str) -> Optional[Entry]:
        entry = self.entries.get(uid or "")
        return entry if entry is not None and entry.kind == kind else None


def parse(text: str, name: str = FILE_NAME) -> tuple:
    """``(entries, problems)`` from the registry's text. Never raises."""
    loader = _NoDuplicates(text)
    loader.duplicates = []
    try:
        doc = loader.get_single_data()
    except yaml.YAMLError as exc:
        return {}, [f"{name} is not valid YAML: {exc}"]
    finally:
        loader.dispose()
    problems = [f"{name} line {line}: UID {key} is listed again (first on line {first})"
                for key, first, line in loader.duplicates]
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        return {}, problems + [f"{name} must hold 'benches' and 'duts' mappings"]
    unknown = sorted(set(doc) - set(KINDS), key=str)
    if unknown:
        problems.append(f"{name}: unknown key(s) {', '.join(map(str, unknown))}; "
                        f"expected {', '.join(KINDS)}")
    entries: Dict[str, Entry] = {}
    for kind in KINDS:
        section = doc.get(kind) or {}  # "" for an empty "duts:" line
        if not isinstance(section, dict):
            problems.append(f"{name}: '{kind}' must be a mapping of UID to {{path, rev}}")
            continue
        for uid, value in section.items():
            uid_text = str(uid).lower()
            where = f"{name} {kind}.{uid}"
            if not _UID_RE.match(uid_text):
                problems.append(f"{where}: '{uid}' is not a UID (12 hex characters, as "
                                f"`lager id new` makes)")
                continue
            if not isinstance(value, dict):
                problems.append(f"{where}: must be {{path: FOLDER, rev: COMMIT}}")
                continue
            extra = sorted(set(value) - {"path", "rev"}, key=str)
            if extra:
                problems.append(f"{where}: unknown key(s) {', '.join(map(str, extra))}")
            path, rev = value.get("path"), value.get("rev")
            if not isinstance(path, str) or not path.strip():
                problems.append(f"{where}: 'path' is required")
                continue
            if not isinstance(rev, str) or not rev.strip():
                problems.append(f"{where}: 'rev' is required: the commit or tag this "
                                f"{'bench' if kind == 'benches' else 'DUT'} is pinned to")
                continue
            path = path.strip().strip("/")
            if os.path.isabs(path) or ".." in path.split("/"):
                problems.append(f"{where}: path '{path}' must be a folder inside the "
                                f"repository")
                continue
            if uid_text in entries:
                other = entries[uid_text]
                problems.append(f"{where}: UID {uid_text} is also {other.kind}.{uid_text}; "
                                f"a UID names one bench or DUT")
                continue
            entries[uid_text] = Entry(uid=uid_text, kind=kind, path=path,
                                      rev=str(rev).strip())
    return entries, problems


def load(start: Optional[str] = None, *, working_copy: bool = False,
         ref: Optional[str] = None) -> Optional[Registry]:
    """The registry for the repository around *start*, or None outside a repository.

    Raises LagerError when the main branch cannot be found or holds no
    registry.
    """
    found = find_registry(start)
    if found is None:
        return None
    root, rel = found
    if working_copy:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            raise LagerError(f"No {FILE_NAME} was found in {root}.")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        reg = Registry(root=root, file=rel, ref=None, commit=None)
    else:
        ref = ref or main_ref(root)
        if ref is None:
            raise LagerError("Cannot find the main branch of this repository.",
                             fixes=["Give --ref BRANCH, or --working-copy to read the "
                                    f"{FILE_NAME} on disk."])
        commit = commit_of(root, ref)
        if commit is None:
            raise LagerError(f"'{ref}' is not a branch, tag or commit in this repository.")
        try:
            text = read_at(root, commit, rel).decode("utf-8")
        except FileNotFoundError:
            if rel != FILE_NAME and path_exists(root, commit, FILE_NAME):
                rel = FILE_NAME
                text = read_at(root, commit, rel).decode("utf-8")
            else:
                raise LagerError(f"{ref} has no {rel}.",
                                 fixes=[f"Add {FILE_NAME} at the top of the repository, "
                                        "or give --working-copy to read an uncommitted one."])
        reg = Registry(root=root, file=rel, ref=ref, commit=commit)
    reg.entries, reg.problems = parse(text, rel)
    return reg


# --------------------------------------------------------------------------- #
# lager id check                                                              #
# --------------------------------------------------------------------------- #

@dataclass
class CheckResult:
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    checked: int = 0


def check(reg: Registry) -> CheckResult:
    """Everything ``lager id check`` verifies: revisions, folders, bench files."""
    from .commands.box import bench_file
    out = CheckResult(errors=list(reg.problems))
    for uid, entry in sorted(reg.entries.items()):
        out.checked += 1
        where = f"{entry.kind}.{uid}"
        commit = commit_of(reg.root, entry.rev)
        if commit is None:
            out.errors.append(f"{where}: revision '{entry.rev}' is not in this repository")
            continue
        if not path_exists(reg.root, commit, entry.path):
            out.errors.append(f"{where}: {entry.path} does not exist at {entry.rev}")
            continue
        if entry.kind == "benches":
            bench_path = f"{entry.path}/bench.yaml"
            try:
                text = read_at(reg.root, commit, bench_path).decode("utf-8")
            except FileNotFoundError:
                out.errors.append(f"{where}: {bench_path} does not exist at {entry.rev}")
            else:
                try:
                    bench = bench_file.load_text(text, f"{bench_path} @ {entry.rev}",
                                                 folder=entry.path)
                except LagerError as exc:
                    out.errors.append(f"{where}: {exc.problem}")
                else:
                    for e in bench.entries:
                        script = e.get("script")
                        if script and not path_exists(
                                reg.root, commit, os.path.normpath(
                                    os.path.join(entry.path, str(script)))):
                            out.errors.append(f"{where}: net '{e['name']}' names script "
                                              f"{script}, which is not in {entry.path} at "
                                              f"{entry.rev}")
        files = files_at(reg.root, commit, entry.path)
        lowered = {f.lower() for f in files}
        for f in files:
            stem, ext = os.path.splitext(f)
            if ext.lower() in _ALTIUM_SUFFIXES and (stem + ".pdf").lower() not in lowered:
                out.warnings.append(f"{where}: {f} has no PDF export beside it "
                                    f"({os.path.basename(stem)}.pdf); agents cannot read "
                                    f"Altium files")
    return out
