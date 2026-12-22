# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Every directory under box/lager is in the box image, or is left out on purpose.

`box.Dockerfile` copies each subpackage with its own COPY line. A new package
with no line passes every unit test, because the tests import from the source
tree, and fails only in a container built from the image. The directories are
read from the source tree here, so a new one fails this file until it has a
COPY line or an entry in LEFT_OUT.
"""
import pathlib

import pytest

PACKAGE = pathlib.Path(__file__).resolve().parents[3] / "box" / "lager"
DOCKERFILE = PACKAGE / "docker" / "box.Dockerfile"
IMAGE_PACKAGE = "/app/lager/lager"

# Directories the image does not hold, and why. A Mac Box's container needs
# `docker` and `hostlink`, and gets them from the source tree: docker_run_argv()
# in cli/deployment/macos_box.py mounts all of box/lager over IMAGE_PACKAGE.
LEFT_OUT = {
    "docker": "build inputs; the Dockerfile copies the files it needs one by one",
    "host": "the macOS host agent, which runs outside the container",
    "hostlink": "imported only with LAGER_HOSTLINK=1, which only a Mac Box sets",
}


def _source_directories(package: pathlib.Path) -> set[str]:
    """Names of the directories in ``package`` that hold a file.

    Bytecode does not count: git leaves a deleted package's __pycache__ behind.
    """
    return {
        entry.name for entry in package.iterdir()
        if entry.is_dir() and not entry.name.startswith((".", "__"))
        and any(f.is_file() and "__pycache__" not in f.parts for f in entry.rglob("*"))
    }


def _copied_directories(dockerfile_text: str) -> set[str]:
    """Names that a ``COPY <name> /app/lager/lager/<name>`` line copies."""
    copied = set()
    for line in dockerfile_text.splitlines():
        words = line.split()
        if len(words) == 3 and words[0].upper() == "COPY":
            name = words[1].rstrip("/")
            if words[2].rstrip("/") == f"{IMAGE_PACKAGE}/{name}":
                copied.add(name)
    return copied


def _not_accounted_for(dockerfile_text: str) -> set[str]:
    return _source_directories(PACKAGE) - _copied_directories(dockerfile_text) - LEFT_OUT.keys()


def test_every_directory_is_copied_or_left_out_on_purpose():
    missing = sorted(_not_accounted_for(DOCKERFILE.read_text(encoding="utf-8")))
    assert missing == [], (
        "box.Dockerfile does not copy these directories of box/lager, so the box image "
        "lacks them. Add a COPY line for each, or an entry in LEFT_OUT with the reason: "
        + ", ".join(missing))


def test_the_left_out_list_is_current():
    left_out = LEFT_OUT.keys()
    assert left_out - _source_directories(PACKAGE) == set(), "listed, but not in box/lager"
    copied = _copied_directories(DOCKERFILE.read_text(encoding="utf-8"))
    assert left_out & copied == set(), "listed as left out, but the image has it"


@pytest.mark.parametrize("replacement", [
    "",
    "# COPY console /app/lager/lager/console",
    "COPY console /app/lager/console",
], ids=["no line", "commented out", "wrong destination"])
def test_a_package_the_image_would_lack_is_caught(replacement):
    line = "COPY console /app/lager/lager/console"
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert text.count(line) == 1
    assert _not_accounted_for(text.replace(line, replacement)) == {"console"}


def test_leftover_bytecode_is_not_a_package(tmp_path):
    (tmp_path / "gone" / "__pycache__").mkdir(parents=True)
    (tmp_path / "gone" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"")
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "__init__.py").write_text("")
    assert _source_directories(tmp_path) == {"kept"}
