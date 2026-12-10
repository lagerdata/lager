# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    cli.core.utils

    Catchall for utility functions

    Migrated from cli/util.py for better code organization.
"""
import sys
import re
import math
import pathlib
import enum
import os
import json
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
from io import BytesIO
import yaml
import requests
import click
import trio
import trio_websocket
import wsproto.frame_protocol as wsframeproto
from .matchers import iter_streams
from ..safe_unpickle import restricted_loads
from ..exceptions import OutputFormatNotSupported


FAILED_TO_RETRIEVE_EXIT_CODE = -1
SIGTERM_EXIT_CODE = 124
SIGKILL_EXIT_CODE = 137


def normalize_exit_code(raw):
    """Turn a box-reported return code into a conventional process exit status.

    The box reports Python's ``Popen.wait()`` value, which is **negative** when
    the process died of a signal: -9 for SIGKILL. Shells render that as 128+N,
    and SIGKILL_EXIT_CODE above is written in that convention -- so a raw -9
    matched nothing, and ``sys.exit(-9)`` left the caller looking at 247
    (256-9), which means nothing to anyone.

    That became reachable once ``--timeout`` grew a ``--kill-after``: GNU
    timeout puts itself in the child's process group, so the SIGKILL it sends at
    the end of the grace window kills the wrapper too, and the box sees -9
    rather than the 137 a shell would have shown. The timeout fired correctly
    and then reported itself as gibberish.

    -1 is deliberately passed through. It is FAILED_TO_RETRIEVE_EXIT_CODE, and
    it is also what ``exec.process.terminate_process`` returns when it had to
    kill a process -- and what SIGHUP death produces. Those three are already
    indistinguishable on the wire; mapping it to 129 would invent a signal
    nobody sent and break the "failed to retrieve" path.

    Args:
        raw: the return code as reported by the box.

    Returns:
        The same value for 0, positive codes and -1; 128+N for death by
        signal N where N >= 2.
    """
    if raw is None:
        return FAILED_TO_RETRIEVE_EXIT_CODE
    if raw < -1:
        return 128 + abs(raw)
    return raw

def stream_output(response, chunk_size=1):
    """
        Stream an http response to stdout
    """
    for chunk in response.iter_content(chunk_size=chunk_size):
        click.echo(chunk, nl=False)
        sys.stdout.flush()

EXIT_FILENO = -1
STDOUT_FILENO = 1
STDERR_FILENO = 2
OUTPUT_CHANNEL_FILENO = 3

def stdout_is_stderr():
    return os.stat(STDOUT_FILENO) == os.stat(STDERR_FILENO)

class StreamDatatypes(enum.Enum):
    """
        The various chunks that can be returned by Lager python
    """
    EXIT = enum.auto()
    STDOUT = enum.auto()
    STDERR = enum.auto()
    OUTPUT = enum.auto()

    def __repr__(self):
        return '<%s.%s>' % (self.__class__.__name__, self.name)

def identity(x):
    return x

class OutputHandler:
    def __init__(self):
        self.encoder = None
        self.len = None
        self.buffer = b''

    DECODERS = {
        1: identity,
        2: restricted_loads,
        3: json.loads,
        4: yaml.safe_load,
    }

    def parse(self):
        while True:
            if self.encoder is None:
                parts = self.buffer.split(b' ', 1)
                if len(parts) == 1:
                    break
                self.encoder = int(parts[0], 10)
                self.buffer = parts[1]

            if self.len is None:
                parts = self.buffer.split(b' ', 1)
                if len(parts) == 1:
                    break
                self.len = int(parts[0], 10)
                self.buffer = parts[1]

            if len(self.buffer) < self.len:
                # The box reads the output channel 1024 bytes at a time, so a
                # larger object arrives over several chunks. Wait for the rest
                # rather than spinning on the partial body.
                break

            encoded = self.buffer[:self.len]
            decoder = self.DECODERS[self.encoder]
            self.buffer = self.buffer[self.len:]
            self.encoder = None
            self.len = None
            yield (StreamDatatypes.OUTPUT, decoder(encoded))

    def receive(self, chunk):
        self.buffer += chunk
        yield from self.parse()


def stream_python_output_v1(response, output_handler=None, frame_observer=None):
    if output_handler is None:
        output_handler = OutputHandler()

    for (fileno, chunk) in iter_streams(response):
        if frame_observer is not None and fileno in (STDOUT_FILENO, STDERR_FILENO, OUTPUT_CHANNEL_FILENO):
            # Raw frames, before the output channel is decoded: the run
            # record's log hash is over the bytes as the box sent them.
            frame_observer(fileno, chunk)
        if fileno == EXIT_FILENO:
            yield (StreamDatatypes.EXIT, int(chunk.decode(), 10))

        if fileno == STDOUT_FILENO:
            yield (StreamDatatypes.STDOUT, chunk)
        elif fileno == STDERR_FILENO:
            yield (StreamDatatypes.STDERR, chunk)
        elif fileno == OUTPUT_CHANNEL_FILENO:
            yield from output_handler.receive(chunk)

def stream_python_output(response, output_handler=None, frame_observer=None):
    version = response.headers.get('Lager-Output-Version')
    if version == '1':
        yield from stream_python_output_v1(response, output_handler, frame_observer)
    else:
        raise OutputFormatNotSupported

async def heartbeat(websocket, timeout, interval):
    '''
    Send periodic pings on WebSocket ``ws``.

    Wait up to ``timeout`` seconds to send a ping and receive a pong. Raises
    ``TooSlowError`` if the timeout is exceeded. If a pong is received, then
    wait ``interval`` seconds before sending the next ping.

    This function runs until cancelled.

    :param ws: A WebSocket to send heartbeat pings on.
    :param float timeout: Timeout in seconds.
    :param float interval: Interval between receiving pong and sending next
        ping, in seconds.
    :raises: ``ConnectionClosed`` if ``ws`` is closed.
    :raises: ``TooSlowError`` if the timeout expires.
    :returns: This function runs until cancelled.
    '''
    try:
        while True:
            with trio.fail_after(timeout):
                await websocket.ping()
            await trio.sleep(interval)
    except trio_websocket.ConnectionClosed as exc:
        if exc.reason is None:
            return
        if exc.reason.code != wsframeproto.CloseReason.NORMAL_CLOSURE or exc.reason.reason != 'EOF':
            raise


def handle_error(error):
    raise error

class SizeLimitExceeded(RuntimeError):
    """
        Raised if zip file size limit exceeded
    """


def _find_venvs(top):
    """Absolute paths of the Python virtual envs (dirs holding pyvenv.cfg) under top."""
    return {
        os.path.abspath(dirpath)
        for (dirpath, dirnames, filenames) in os.walk(top, onerror=handle_error, followlinks=True)
        if 'pyvenv.cfg' in filenames
    }


def _keep_dirs(dirpath, dirnames, venvs):
    """The subdirectories of dirpath to descend into: not .git (or .git*), not a virtual env."""
    return [
        d for d in dirnames
        if not d.startswith('.git') and os.path.abspath(os.path.join(dirpath, d)) not in venvs
    ]


def zip_dir(root, extra_files, max_content_size=math.inf, include_dirs=None, manifest=None):
    """
        Zip a directory into memory

        Args:
            root: Main directory to zip
            extra_files: List of individual files to include
            max_content_size: Maximum uncompressed size limit
            include_dirs: Dict mapping destination path -> source path for additional directories to include
                         e.g., {"dtest": "/abs/path/to/dtest"} will add dtest/* to the zip
            manifest: optional dict, filled with archive path -> absolute
                source path for every file written. The run record uses it
                to say where each file the box received sits in the repo.
    """
    if include_dirs is None:
        include_dirs = {}
    if manifest is None:
        manifest = {}

    rootpath = pathlib.Path(root)
    archive = BytesIO()
    total_size = 0
    with ZipFile(archive, 'w') as zip_archive:
        # Walk once to find and exclude any python virtual envs
        venvs = _find_venvs(root)

        # Walk again to grab everything that's not excluded
        for (dirpath, dirnames, filenames) in os.walk(root, onerror=handle_error, followlinks=True):
            dirnames[:] = _keep_dirs(dirpath, dirnames, venvs)

            for name in filenames:
                if name.endswith('.pyc'):
                    continue
                full_name = pathlib.Path(dirpath) / name
                stat_result = os.stat(full_name)
                total_size += os.path.getsize(full_name)
                if total_size > max_content_size:
                    raise SizeLimitExceeded

                fileinfo = ZipInfo(str(full_name.relative_to(rootpath)))
                fileinfo.create_system = 3  # mark as Unix so permissions are honored on extract
                # Preserve the original Unix mode (type + permissions) so executables stay runnable.
                fileinfo.external_attr = stat_result.st_mode << 16
                with open(full_name, 'rb') as f:
                    zip_archive.writestr(fileinfo, f.read(), ZIP_DEFLATED)
                manifest[fileinfo.filename] = os.path.abspath(full_name)

        # Add extra individual files
        for extra in extra_files:
            source_file = pathlib.Path(extra)
            basename = os.path.basename(extra)
            fileinfo = ZipInfo(basename)
            fileinfo.create_system = 3
            fileinfo.external_attr = os.stat(source_file).st_mode << 16
            with open(source_file, 'rb') as f:
                zip_archive.writestr(fileinfo, f.read(), ZIP_DEFLATED)
            manifest[fileinfo.filename] = os.path.abspath(source_file)

        # Add include directories
        for dest_path, source_path in include_dirs.items():
            if not os.path.exists(source_path):
                # Skip non-existent paths (warning should be shown by caller)
                continue

            if not os.path.isdir(source_path):
                # Skip non-directories
                continue

            source_pathlib = pathlib.Path(source_path)

            # Find virtual envs in the include directory
            include_venvs = _find_venvs(source_path)

            # Walk the include directory and add files at the destination path
            for (dirpath, dirnames, filenames) in os.walk(source_path, onerror=handle_error, followlinks=True):
                dirnames[:] = _keep_dirs(dirpath, dirnames, include_venvs)

                for name in filenames:
                    if name.endswith('.pyc'):
                        continue

                    full_name = pathlib.Path(dirpath) / name
                    stat_result = os.stat(full_name)
                    total_size += os.path.getsize(full_name)
                    if total_size > max_content_size:
                        raise SizeLimitExceeded

                    # Calculate relative path from source directory
                    rel_path = full_name.relative_to(source_pathlib)
                    # Add to zip at destination path
                    zip_path = os.path.join(dest_path, str(rel_path))

                    fileinfo = ZipInfo(zip_path)
                    fileinfo.create_system = 3
                    fileinfo.external_attr = stat_result.st_mode << 16
                    with open(full_name, 'rb') as f:
                        zip_archive.writestr(fileinfo, f.read(), ZIP_DEFLATED)
                    manifest[fileinfo.filename] = os.path.abspath(full_name)

    return archive.getbuffer()


#: A `--version` value that names a released tag, with or without the leading
#: `v` and including the pre-release suffixes releases actually use. Must stay
#: in agreement with `resolve_version_ref` in cli/commands/utility/update.py,
#: which does the richer parse (it needs the captured version, not a verdict).
#: test/unit/cli/test_deployed_ref.py pins the two together, so a change to one
#: that the other does not follow fails CI rather than silently making a branch
#: deploy read as a release.
_RELEASE_TAG_RE = re.compile(
    r'^v?\d+\.\d+\.\d+(?:-(?:rc|alpha|beta|preview)\d*)?$'
)


def looks_like_release_tag(ref):
    """True when `ref` names a release tag rather than a branch or a SHA.

    Used to flag a box running unreleased code. A box deployed from a branch
    is indistinguishable from one on the release tag by version number alone,
    because a branch not yet bumped past the last release declares the same
    `__version__` -- which is the whole of issue #266.
    """
    if not ref:
        return False
    return bool(_RELEASE_TAG_RE.match(ref.strip()))
