# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Python script execution commands.

This module provides CLI commands for running Python scripts on Lager boxes.
"""
import os
import shutil
import gzip
import codecs
import json
import uuid
import sys
import atexit
import threading
import itertools
import functools
import signal
import select
import socket
import tempfile
import requests
import click
import trio

from .debug.tunnel import serve_tunnel
from ...context import get_default_box
from ...core.utils import (
    normalize_exit_code,
    stream_python_output, zip_dir, SizeLimitExceeded,
    FAILED_TO_RETRIEVE_EXIT_CODE,
    SIGTERM_EXIT_CODE,
    SIGKILL_EXIT_CODE,
    StreamDatatypes,
    stdout_is_stderr,
)
from ...core.net_helpers import json_object
from ...core.param_types import EnvVarType, PortForwardType
from ... import run_record as _run_record
from ...exceptions import OutputFormatNotSupported

# Where files lived on the box when --download took a path to one of them.
_OLD_DOWNLOAD_ROOTS = ('/tmp/lager-output', '/tmp/lager-results', '/tmp/lager-job-output')

MAX_ZIP_SIZE = 20_000_000  # Max size of zipped folder in bytes

def _default_sigpipe():
    """Restore SIGPIPE's default (fatal) disposition for pipeline support,
    so `lager python script.py | head` exits gracefully when the downstream
    process closes.

    Called per-invocation from the command paths, NOT at import: flipping the
    process-wide disposition as an import side effect meant any process that
    merely imported this module (pytest most notably) was killed with exit
    141 whenever any thread later wrote to a closed pipe or socket, instead
    of getting the normal ignorable BrokenPipeError.

    Main-thread-only for the same reason as the SIGINT handler: the TUI calls
    run_python_internal from worker threads, and signal.signal() raises
    ValueError off the main thread (and a TUI is never a shell pipeline).
    """
    if (hasattr(signal, 'SIGPIPE')
            and threading.current_thread() is threading.main_thread()):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

_ORIGINAL_SIGINT_HANDLER = signal.getsignal(signal.SIGINT)

# Signals that mean "stop this job". Only SIGINT used to be handled, so
# `kill -TERM` -- and the second rung of a GitHub Actions cancellation, and a
# dropped SSH session -- killed the client at its default disposition. That
# skipped both auto-lock release paths (the `finally` in `python` and the
# atexit above) AND never sent the kill RPC, so the box lock leaked and the
# box-side script was left for the disconnect reaper to notice.
_STOP_SIGNALS = tuple(
    getattr(signal, name)
    for name in ('SIGINT', 'SIGTERM', 'SIGHUP')
    if hasattr(signal, name)
)

# Captured the first time we install a handler, so that restoring works even
# when a previous run left ours in place. SIGINT is seeded from import time to
# preserve the disposition the SIGINT-only version restored.
_ORIGINAL_STOP_HANDLERS = {signal.SIGINT: _ORIGINAL_SIGINT_HANDLER}


# ---------------------------------------------------------------------------
# Auto-lock plumbing for `lager python`
# ---------------------------------------------------------------------------
# The CLI registers (box_ip, holder) in this dict for the duration of the
# run. Signal handlers, atexit, and the regular finally path all read from it
# so the lock is released no matter how the process dies.
#
# We use a module-level dict (rather than passing state around) because the
# release paths sit far apart (signal handler installed by sigint_handler,
# `_do_exit` for streamed exit, atexit for "everything else").
_AUTO_LOCK_STATE = {
    'active': False,        # True between acquire and the first release attempt
    'released': False,      # True once any path has released the lock
    'box_ip': None,
    'holder': None,
    'box_label': None,      # human-readable name for messages
    'detach': False,        # if True we never release at CLI exit
    'offer_to_box': False,  # if True, hand this lock's lifetime to the box
}


def _auto_lock_release(reason=''):
    """Release the auto-lock if we hold one and haven't released it yet.

    Idempotent. Safe to call from signal handlers, atexit, and finally
    blocks. Skipped entirely for ``--detach`` runs (the lock is intentionally
    retained for the detached process).
    """
    if not _AUTO_LOCK_STATE['active'] or _AUTO_LOCK_STATE['released']:
        return
    if _AUTO_LOCK_STATE['detach']:
        return
    from ...box_storage import release_box_lock
    _AUTO_LOCK_STATE['released'] = True
    try:
        release_box_lock(_AUTO_LOCK_STATE['box_ip'], _AUTO_LOCK_STATE['holder'])
    except Exception:  # pylint: disable=broad-except
        pass


# atexit fires for "normal" interpreter exits and for sys.exit(); it does NOT
# fire for os._exit or for fatal signals that aren't caught. Those paths are
# covered by the explicit signal handler in sigint_handler and the box-side
# TTL/heartbeat reap.
atexit.register(_auto_lock_release, 'atexit')


def _detach_lock_holder():
    """The holder string to offer the box, or None.

    Only a lock this invocation freshly acquired is ours to hand over. A
    resumed `lager boxes lock` reservation carries the same holder string on a
    dev machine (both fall back to ``get_lager_user()``), so offering that one
    would let a detached run end a deliberate hold on the bench.
    """
    if not _AUTO_LOCK_STATE['offer_to_box']:
        return None
    return _AUTO_LOCK_STATE['holder']


def _detach_lock_handoff(data, box_label):
    """Report who holds the box lock after a detached launch, and arm the TTL.

    The CLI acquires an eternal lock and only downgrades it to a TTL once the
    box has said it is heartbeating that lock. Doing it the other way round --
    acquiring with a TTL and trusting the box to refresh it -- silently breaks
    against any box too old to know about the ``lock_holder`` field: the lock
    would lapse after one TTL while the detached job was still driving the
    bench. So an unconfirmed handoff keeps exactly today's behavior, banner
    included.

    Args:
        data: the parsed detach response, or None if it could not be read
        box_label: box name or IP, for the message
    """
    holder = _detach_lock_holder()
    if not holder:
        return

    if not (data or {}).get('lock_held_by_box'):
        click.secho(
            f"Box '{box_label}' locked for detached run; "
            f"release with: lager boxes unlock --box {box_label}",
            fg='yellow', err=True,
        )
        return

    # Confirmed. Re-acquire with a TTL so the lock still lapses if the box's
    # own service dies mid-job -- the one case an explicit release cannot
    # cover. Same-holder re-acquire rewrites the TTL for ephemeral/ci holders
    # and deliberately refuses to for reservations.
    from ...box_storage import (
        acquire_box_lock,
        default_auto_holder_type,
        default_lock_ttl_seconds,
    )
    try:
        acquire_box_lock(
            _AUTO_LOCK_STATE['box_ip'],
            box_label,
            holder,
            holder_type=default_auto_holder_type(),
            ttl_seconds=default_lock_ttl_seconds(),
            wait_seconds=0,
        )
    except Exception:
        # The job is running and the box is heartbeating its lock; failing to
        # arm the backstop is not worth failing the launch over.
        pass

    click.secho(
        f"Box '{box_label}' is held for the detached run and released when it "
        f"ends; to free it sooner: lager boxes unlock --box {box_label}",
        fg='yellow', err=True,
    )


# The heartbeat thread used to live here. It moved to
# ``cli.box_storage.HeartbeatThread`` when the admin commands
# (`install`/`uninstall`/`update`/`install-wheel`) also needed
# auto-locking with heartbeat; one shared implementation keeps `lager
# python` and the admin commands in sync on retry policy + warning
# semantics. The private alias below preserves call-sites in this file.
from ...box_storage import HeartbeatThread as _HeartbeatThread  # noqa: E402


def sigint_handler(kill_python, box_ip, _sig, _frame):
    """
    Handle a stop signal by restoring the old handlers (so that a subsequent
    Ctrl+C, or SIGTERM from a supervisor, will actually stop python) and
    sending SIGTERM to the running docker container.

    Reached from SIGINT, SIGTERM, and SIGHUP -- see ``_STOP_SIGNALS``. All
    three are restored, not just the one that fired: an impatient operator
    should be able to break out of a hung kill RPC with whichever signal is
    to hand, which is the same escape hatch the SIGINT-only version offered.

    The auto-lock is NOT released from this handler; instead the lock is
    released by:
      * the ``try/finally`` wrapping the ``python`` command body, which
        runs once ``kill_python`` causes the streaming loop to unwind
        normally, AND
      * the ``atexit``-registered ``_auto_lock_release`` as a final
        belt-and-suspenders.

    Why we don't call ``_auto_lock_release`` here: per Gemini PR#79
    review, doing synchronous HTTP from a Python signal handler invites
    reentrancy issues if the handler interrupts an in-flight network
    operation on the same thread. ``kill_python`` is unavoidable
    (that's the whole point of the handler), but the lock release is
    redundant with the finally/atexit paths and gains us nothing.

    Note: prior versions also POSTed /cache/clear to hardware_service here
    (the v0.16.5 band-aid). v0.16.8 routes all hardware access through a
    single shared pyvisa session per VISA address that's *meant* to persist
    across CLI calls; clearing it on every script exit defeated that and
    re-introduced the libusb release-interface race that surfaced as
    [Errno 16] Resource busy on the next open. Removed.
    """
    click.echo(' Attempting to stop Lager Python job')
    _restore_stop_handlers()
    try:
        kill_python(signal.SIGTERM)
    except requests.exceptions.RequestException as exc:
        # The RPC is bounded, so an unreachable or wedged box surfaces here
        # rather than hanging. Raising out of a signal handler would unwind
        # the streaming loop from whatever line it happened to interrupt, so
        # report and let the stream end on its own instead. The script may
        # still be running on the box.
        click.secho(f'Failed to stop job on {box_ip}: {exc}', fg='red', err=True)


def _install_stop_handlers(kill_python, box_ip):
    """Route every signal in ``_STOP_SIGNALS`` through ``sigint_handler``.

    No-op off the main thread: signal.signal() raises ValueError there, and
    the Net TUI runs box calls on worker threads (run_box_job). SIGINT is
    delivered to the main thread regardless, so a worker-thread run has
    nothing to install.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    handler = functools.partial(sigint_handler, kill_python, box_ip)
    for sig in _STOP_SIGNALS:
        _ORIGINAL_STOP_HANDLERS.setdefault(sig, signal.getsignal(sig))
        signal.signal(sig, handler)


def _restore_stop_handlers():
    """Put every stop signal back to the disposition it had before we ran."""
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in _STOP_SIGNALS:
        original = _ORIGINAL_STOP_HANDLERS.get(sig)
        # getsignal returns None for a handler installed from C, which
        # signal.signal() will not accept back.
        if original is not None:
            signal.signal(sig, original)


def _download_one(session, box, box_path, local):
    """Download one file from the box to ``local``. Returns True on success."""
    try:
        with session.download_file(box, box_path) as resp:
            if resp.status_code >= 400:
                if resp.status_code == 404:
                    # The :9000 handler's file-missing 404 is JSON with an
                    # 'error' key; a bare Flask HTML 404 means the route
                    # itself is absent — an old box image without the
                    # :9000 download-file endpoint.
                    error_msg = (json_object(resp) or {}).get('error')
                    if error_msg:
                        click.secho(f'Failed to download {box_path}: {error_msg}', fg='red', err=True)
                    else:
                        click.secho(
                            f'Failed to download {box_path}: this box image has no '
                            f'download-file endpoint on :9000 — run: lager update',
                            fg='red', err=True,
                        )
                else:
                    error_msg = (json_object(resp) or {}).get('error', resp.text)
                    click.secho(f'Failed to download {box_path}: HTTP {resp.status_code} - {error_msg}', fg='red', err=True)
                return False

            # DirectHTTPSession returns raw files, backend returns gzipped
            # Detect format by checking magic bytes (gzip starts with 0x1f8b)
            content = resp.content
            is_gzipped = len(content) >= 2 and content[0] == 0x1f and content[1] == 0x8b
            os.makedirs(os.path.dirname(local) or '.', exist_ok=True)
            with open(local, 'wb') as f_out:
                f_out.write(gzip.decompress(content) if is_gzipped else content)
            return True
    except requests.HTTPError as exc:
        if hasattr(exc, 'response') and exc.response.status_code == 404:
            click.secho(f'Failed to download {box_path}: File not found', fg='red', err=True)
        else:
            click.secho(f'Failed to download {box_path}: {exc}', fg='red', err=True)
    except Exception as exc:  # pylint: disable=broad-except
        click.secho(f'Failed to download {box_path}: {exc}', fg='red', err=True)
    return False


def _download_run(session, box, run, download):
    """Fetch the run's record and, with ``download``, every output it lists.

    Everything lands in one folder named after the run, in the current
    directory: the outputs where the run wrote them below its output folder,
    and the record beside them. The files are then checked against the record.
    """
    record = _run_record.fetch(session, box, run['run_id'])
    if record is None:
        return
    folder = _run_record.run_folder(record, run['run_id'])
    downloaded = {}
    if download:
        for entry in record.get('outputs') or []:
            name = entry.get('name')
            if not name or entry.get('sha256') is None:
                continue  # an older client's --download BOX_PATH that did not exist
            relative = _run_record.local_path(record, name)
            if relative is None:
                click.secho(f'Not downloading {name}: its name leaves the run folder', fg='red', err=True)
                continue
            local = os.path.join(folder, relative)
            if _download_one(session, box, name, local):
                downloaded[name] = local
    if _run_record.save(record, folder) is None:
        return
    for problem in _run_record.check(record, run['log_hasher'], downloaded):
        click.secho(f'Run record: {problem}', fg='yellow', err=True)


def _do_exit(exit_code, box, session, download, run=None):
    """Report the exit, download the run's files and record, and exit.

    ``run`` is ``{'run_id', 'log_hasher'}`` when this run's record should be
    fetched and saved, else None. ``download`` says whether its output files
    come too; a run whose stream broke saves only the record.
    """
    if exit_code == FAILED_TO_RETRIEVE_EXIT_CODE:
        click.secho('Failed to retrieve script exit code.', fg='red', err=True)
    elif exit_code == SIGTERM_EXIT_CODE:
        click.secho('Script terminated due to timeout.', fg='red', err=True)
    elif exit_code == SIGKILL_EXIT_CODE:
        click.secho('Script forcibly killed due to timeout.', fg='red', err=True)

    # Release the auto-lock before sys.exit, so the lock is freed
    # synchronously rather than relying on atexit running on the way out.
    _auto_lock_release('do_exit')

    # Note: prior versions POSTed /cache/clear to hardware_service here.
    # v0.16.8 owns one persistent pyvisa session per VISA address inside
    # hardware_service and shares it across CLI/TUI/script callers, so
    # clearing it on every script exit was actively harmful — it tore down
    # the session another caller might still need and forced a re-open
    # that often raced with libusb's async release-interface (surfaced as
    # [Errno 16] Resource busy). Removed.

    if run is not None:
        _download_run(session, box, run, download)
    sys.exit(exit_code)


def debug_tunnel(ctx, box):
    host = 'localhost'
    port = 5555
    connection_params = ctx.obj.websocket_connection_params(socktype='pdb', gateway_id=box)
    try:
        trio.run(serve_tunnel, host, port, connection_params, None)
    except PermissionError as exc:
        click.secho(str(exc), fg='red', err=True)
        if ctx.obj.debug:
            raise
    except OSError as exc:
        if ctx.obj.debug:
            raise


_SIGNAL_MAP = {
    'SIGINT': 2,
    'SIGQUIT': 3,
    'SIGABRT': 6,
    'SIGKILL': 9,
    'SIGUSR1': 10,
    'SIGUSR2': 12,
    'SIGTERM': 15,
    'SIGSTOP': 19,
}

_SIGNAL_CHOICES = click.Choice(list(_SIGNAL_MAP.keys()), case_sensitive=False)


def _box_error_detail(resp):
    """The ``error`` the box put in an error response's JSON body, or None."""
    try:
        data = resp.json()
    except ValueError:
        return None
    error = data.get('error') if isinstance(data, dict) else None
    return str(error) if error else None


def _get_signal_number(name):
    return _SIGNAL_MAP[name.upper()]


def collect_output_callback(datatype, content, context):
    if context is None:
        context = b''
    if datatype == StreamDatatypes.EXIT:
        return (True, context)
    elif datatype == StreamDatatypes.STDOUT:
        context += content
    elif datatype == StreamDatatypes.STDERR:
        click.echo(content.decode("utf-8", errors="ignore"), nl=False, err=True)
    elif datatype == StreamDatatypes.OUTPUT:
        click.echo(content)
    return False, context


RUNNER_PYTEST = 'pytest'


def pytest_args(runnable, test_timeout, args):
    """The arguments a ``--pytest`` run sends, ahead of the user's own.

    A single file is uploaded under its own name and named to pytest, so it
    runs whatever it is called (pytest itself collects only ``test_*.py``
    from a folder). The per-test timeout is the plugin's own option.
    """
    lead = []
    if os.path.isfile(runnable):
        lead.append(os.path.basename(runnable))
    if test_timeout:
        lead.append(f'--lager-test-timeout={test_timeout:g}')
    return tuple(lead) + tuple(args)


def box_supports_pytest(box_ip):
    """Whether the box runs ``runner=pytest`` (its /status capability).

    False on any failure to ask: an older box ignores the field and would
    run main.py instead, so not knowing is treated as not supported.
    """
    import requests
    from ...core.custom_drivers import NET_HTTP_PORT
    from ...gateway_auth import auth_headers_for_box
    try:
        resp = requests.get(f'http://{box_ip}:{NET_HTTP_PORT}/status',
                            headers=auth_headers_for_box(box_ip), timeout=10)
        caps = (json_object(resp) or {}).get('capabilities')
    except Exception:  # pylint: disable=broad-except
        return False
    return isinstance(caps, dict) and caps.get('pythonPytest') is True


def run_python_internal_get_output(ctx, runnable, box, env, passenv, kill, download, allow_overwrite, signum, timeout, detach, port, org, args, extra_files=None):
    return run_python_internal(ctx, runnable, box, env, passenv, kill, download, allow_overwrite, signum, timeout, detach, port, org, args, extra_files=None, callback=collect_output_callback)


def run_python_internal(ctx, runnable, box, env, passenv, kill, download, allow_overwrite, signum, timeout, detach, port, org, args, extra_files=None, callback=None, dut_name=None, watch_stdin_resume=True, labels=None, save_run_record=False, runner=None, test_timeout=None):
    _default_sigpipe()
    if extra_files is None:
        extra_files = []
    if runner:
        args = pytest_args(runnable, test_timeout, args)

    # Every name must be set here: the value is read now, and a missing one
    # used to surface as a bare KeyError traceback.
    missing = [name for name in passenv if name not in os.environ]
    if missing:
        raise click.UsageError(
            f'--passenv: not set in this environment: {", ".join(missing)}')

    # Use appropriate session based on whether box is an IP address
    box_ip = box
    if box_ip is None:
        box_ip = get_default_box(ctx)

    # Auto-detect dut_name if not provided
    # This allows username lookup to work even when commands don't explicitly pass dut_name
    if dut_name is None and box_ip:
        from ...box_storage import get_box_ip, get_box_name_by_ip

        # Try forward lookup: is box_ip a box name?
        resolved_ip = get_box_ip(box_ip)
        if resolved_ip:
            dut_name = box_ip  # Preserve the box name for username lookup
            box_ip = resolved_ip  # Use the IP for the session
        else:
            # Try reverse lookup: is box_ip an IP with a saved box name?
            dut_name = get_box_name_by_ip(box_ip)
            # If found, dut_name is set; if not, it stays None (will use default username)

    session = ctx.obj.get_session_for_box(box_ip, box_name=dut_name)

    if kill:
        signum = _get_signal_number(signum)
        resp = session.kill_python(box_ip, None, signum)
        resp.raise_for_status()
        return

    # Note: debug_tunnel (cloud PDB tunneling) was removed in open source version
    # Remote debugging now uses direct SSH connections instead

    post_data = [
        ('stdout_is_stderr', stdout_is_stderr()),
        ('detach', '1' if detach else '0'),
    ]
    if detach:
        # Ask the box to hold the lock for as long as this job runs. Sent only
        # for a lock we just acquired -- see _detach_lock_holder.
        detach_lock_holder = _detach_lock_holder()
        if detach_lock_holder:
            post_data.append(('lock_holder', detach_lock_holder))
    if org:
        post_data.append(('org', org))
    if runner:
        post_data.append(('runner', runner))

    post_data.extend(
        zip(itertools.repeat('args'), args)
    )
    post_data.extend(
        zip(itertools.repeat('env'), env)
    )
    lager_process_id = str(uuid.uuid4())
    post_data.append(('env', f'LAGER_PROCESS_ID={lager_process_id}'))
    post_data.append(('env', f'LAGER_RUNNABLE={runnable}'))
    post_data.extend(
        zip(itertools.repeat('env'), [f'{name}={os.environ[name]}' for name in passenv])
    )
    post_data.extend(
        zip(itertools.repeat('portforwards'), [json.dumps(p._asdict()) for p in port])
    )

    if timeout is not None:
        post_data.append(('timeout', timeout))

    # What was sent, for the run record: the bytes the box will hash, and the
    # local file each archive entry came from.
    sent_script = None   # (bytes, name, source path)
    sent_module = None   # (zip bytes, {archive path: source path})

    # Find and read includes from nearest .lager file
    include_dirs = {}
    if os.path.isfile(runnable):
        search_path = os.path.dirname(os.path.abspath(runnable))
    elif os.path.isdir(runnable):
        search_path = os.path.abspath(runnable)
    else:
        search_path = os.getcwd()

    # Search for .lager file starting from runnable location
    from ...config import make_config_path, get_includes_from_config, LAGER_CONFIG_FILE_NAME
    config_search_dir = search_path
    config_file = None
    while True:
        potential_config = make_config_path(config_search_dir)
        if os.path.exists(potential_config):
            config_file = potential_config
            break
        parent = os.path.dirname(config_search_dir)
        if parent == config_search_dir:
            break
        config_search_dir = parent

    if config_file:
        include_dirs = get_includes_from_config(config_file)
        # Validate includes and warn if paths don't exist
        for dest_path, source_path in list(include_dirs.items()):
            if not os.path.exists(source_path):
                click.secho(f'Warning: Include path "{source_path}" (for "{dest_path}") does not exist, skipping', fg='yellow', err=True)
                del include_dirs[dest_path]
            elif not os.path.isdir(source_path):
                click.secho(f'Warning: Include path "{source_path}" (for "{dest_path}") is not a directory, skipping', fg='yellow', err=True)
                del include_dirs[dest_path]

    if os.path.isfile(runnable):
        if extra_files or include_dirs or runner:
            # Single file with extra files or includes: create temp dir, zip everything as a module
            with tempfile.TemporaryDirectory() as temp_dir:
                # Copy the main script to the temp directory as main.py
                # (box expects main.py when running a module). A pytest run
                # keeps the file's own name, so test ids read as the user wrote
                # them; pytest_args() has already named it to pytest.
                entry_name = os.path.basename(runnable) if runner else 'main.py'
                temp_script_path = os.path.join(temp_dir, entry_name)
                shutil.copy2(runnable, temp_script_path)

                manifest = {}
                try:
                    max_content_size = MAX_ZIP_SIZE * 2
                    zipped_folder = zip_dir(temp_dir, extra_files, max_content_size=max_content_size, include_dirs=include_dirs, manifest=manifest)
                except SizeLimitExceeded:
                    click.secho(f'Folder content exceeds max size of {max_content_size:,} bytes', err=True, fg='red')
                    ctx.exit(1)

                if len(zipped_folder) > MAX_ZIP_SIZE:
                    click.secho(f'Zipped module content exceeds max size of {MAX_ZIP_SIZE:,} bytes', err=True, fg='red')
                    ctx.exit(1)

                # main.py is a temporary copy; the file it came from is the runnable.
                manifest[entry_name] = os.path.abspath(runnable)
                sent_module = (bytes(zipped_folder), manifest)
                post_data.append(('module', zipped_folder))
        else:
            # Single file without extra files or includes: upload as script (original behavior)
            with open(runnable, 'rb') as f:
                script_content = f.read()
            # Use BytesIO to create a file-like object that can be read multiple times
            import io
            script_file = io.BytesIO(script_content)
            sent_script = (script_content, os.path.basename(runnable), os.path.abspath(runnable))
            post_data.append(('script', (os.path.basename(runnable), script_file, 'application/octet-stream')))
    elif os.path.isdir(runnable):
        manifest = {}
        try:
            max_content_size = MAX_ZIP_SIZE * 2
            zipped_folder = zip_dir(runnable, extra_files, max_content_size=max_content_size, include_dirs=include_dirs, manifest=manifest)
        except SizeLimitExceeded:
            click.secho(f'Folder content exceeds max size of {max_content_size:,} bytes', err=True, fg='red')
            ctx.exit(1)

        if len(zipped_folder) > MAX_ZIP_SIZE:
            click.secho(f'Zipped module content exceeds max size of {MAX_ZIP_SIZE:,} bytes', err=True, fg='red')
            ctx.exit(1)

        sent_module = (bytes(zipped_folder), manifest)
        post_data.append(('module', zipped_folder))
    else:
        # Was a bare ValueError, i.e. a traceback. Anything reaching here has
        # already resolved the box and validated its arguments, so the failure
        # reads as a box problem unless it says otherwise.
        from ...errors import LagerError
        raise LagerError(
            f'{runnable} does not exist',
            cause='It is neither a file nor a directory on this machine.',
            fixes=['Check the path, then re-run.'],
        )

    # The client's half of the run record. Never fatal: a description the
    # client cannot build only means the record has less in clientAsserted.
    try:
        git, toplevel = _run_record.git_context(runnable)
        if sent_module is not None:
            files = _run_record.client_files(module_bytes=sent_module[0], manifest=sent_module[1],
                                             toplevel=toplevel)
        elif sent_script is not None:
            files = _run_record.client_files(script_bytes=sent_script[0], script_name=sent_script[1],
                                             script_source=sent_script[2], toplevel=toplevel)
        else:
            files = []
        post_data.append((_run_record.CLIENT_FIELD, _run_record.build_client_field(
            runnable=runnable, argv=sys.argv, passenv=passenv,
            labels=labels, files=files, git=git, toplevel=toplevel,
        )))
    except Exception as exc:  # pylint: disable=broad-except
        if ctx.obj and getattr(ctx.obj, 'debug', False):
            raise
        click.secho(f'Run record: cannot describe this run: {exc}', fg='yellow', err=True)

    try:
        resp = session.run_python(box_ip, files=post_data, run_id=lager_process_id)
    except requests.exceptions.Timeout:
        click.secho(f'Error: Connection to box timed out ({box_ip})', fg='red', err=True)
        click.secho('Check that the box is online and not overloaded.', err=True)
        ctx.exit(1)
    except requests.exceptions.ConnectionError as e:
        error_str = str(e).lower()
        if 'connection refused' in error_str:
            click.secho(f'Error: Connection refused by box ({box_ip})', fg='red', err=True)
            click.secho('The box service can be down.', err=True)
            click.secho(f'Check that the Docker container runs: lager ssh --box {box_ip} -- docker ps', err=True)
        elif 'no route to host' in error_str or 'network is unreachable' in error_str:
            click.secho(f'Error: No route to host ({box_ip})', fg='red', err=True)
            click.secho('Check your network connection and that Tailscale/VPN is connected.', err=True)
        elif 'name or service not known' in error_str or 'nodename nor servname' in error_str:
            click.secho(f'Error: The hostname did not resolve ({box_ip})', fg='red', err=True)
            click.secho('Check the box name or IP address is correct.', err=True)
        else:
            click.secho(f'Error: The box did not answer ({box_ip})', fg='red', err=True)
            click.secho(f'Details: {e}', err=True)
        ctx.exit(1)
    except requests.exceptions.RequestException as e:
        click.secho(f'Error: HTTP request failed: {e}', fg='red', err=True)
        ctx.exit(1)

    # Check for HTTP errors before trying to parse streaming response
    if resp.status_code >= 400:
        # What the box said is the diagnosis; the generic hints below are only
        # a fallback. A collected-mode box refusing a run it cannot record
        # answers 503 with the cause and the fix, and printing "try again
        # later" over that sent people chasing an outage that did not exist.
        detail = _box_error_detail(resp)
        if resp.status_code == 401:
            click.secho('Error: Authentication failed (HTTP 401)', fg='red', err=True)
            hint = 'Check box connectivity with: lager hello'
        elif resp.status_code == 403:
            click.secho('Error: Access forbidden (HTTP 403)', fg='red', err=True)
            hint = 'You do not have permission to access this box.'
        elif resp.status_code == 404:
            click.secho('Error: Resource not found (HTTP 404)', fg='red', err=True)
            hint = 'The box endpoint does not exist. Check that the box is set up correctly.'
        elif resp.status_code == 500:
            click.secho('Error: Internal server error on box (HTTP 500)', fg='red', err=True)
            hint = 'Check box logs with: lager logs --box [BOX_NAME]'
        elif resp.status_code == 502:
            click.secho('Error: Bad gateway (HTTP 502)', fg='red', err=True)
            hint = 'The box service can be restarting. Try again in a few seconds.'
        elif resp.status_code == 503:
            click.secho('Error: Service unavailable (HTTP 503)', fg='red', err=True)
            hint = 'The box service is temporarily unavailable. Try again later.'
        else:
            click.secho(f'Error: Box returned HTTP {resp.status_code}', fg='red', err=True)
            hint = resp.text.strip() or None
        if detail:
            click.echo(detail, err=True)
        elif hint:
            click.echo(hint, err=True)
        ctx.exit(1)

    # Handle detached mode: parse JSON response and return immediately
    if detach:
        box_label = dut_name or box_ip
        # The id we need is the one we minted and sent, so a response we cannot
        # read costs us nothing but the confirmation.
        # A reply that is not an object (an HTML page, an array, null) is
        # one we cannot read; the handoff below treats it as unconfirmed.
        data = json_object(resp) or {}
        process_id = data.get('lager_process_id') or lager_process_id
        reattach = f'lager python --reattach {process_id} --box {box_label}'
        kill = f'lager python --kill {process_id} --box {box_label}'
        from ...output import emit, wants_json
        if wants_json():
            emit({'process_id': process_id, 'box': box_label,
                  'reattach': reattach, 'kill': kill})
        else:
            click.echo(f'Process detached (Process ID: {process_id})')
            click.echo(f'To reattach: {reattach}')
            click.echo(f'To kill: {kill}')
        _detach_lock_handoff(data, box_label)
        return

    kill_python = functools.partial(session.kill_python, box_ip, lager_process_id)
    _install_stop_handlers(kill_python, box_ip)

    # Let the user resume a lager.pause() breakpoint by pressing Enter. The box
    # prints the breakpoint banner to the streamed stderr; this just turns a
    # local keypress into a resume request.
    if _should_watch_stdin_for_resume(watch_stdin_resume, callback):
        threading.Thread(
            target=_watch_stdin_for_resume,
            args=(session, box_ip, lager_process_id),
            daemon=True,
        ).start()

    log_hasher = _run_record.LogHasher()
    run = {'run_id': lager_process_id, 'log_hasher': log_hasher} if save_run_record else None
    try:
        done = False
        context = None
        for (datatype, content) in stream_python_output(resp, frame_observer=log_hasher):
            if callback:
                done, context = callback(datatype, content, context)
                if done:
                    return context
            else:
                if datatype == StreamDatatypes.EXIT:
                    _do_exit(normalize_exit_code(content), box_ip, session, download, run)
                elif datatype == StreamDatatypes.STDOUT:
                    click.echo(content.decode("utf-8", errors="ignore"), nl=False)
                elif datatype == StreamDatatypes.STDERR:
                    click.echo(content.decode("utf-8", errors="ignore"), nl=False, err=True)
                elif datatype == StreamDatatypes.OUTPUT:
                    click.echo(content)

        if not callback:
            # The stream ended with no exit frame: the connection dropped, or
            # the box died mid-run. That is not a success, whatever happened
            # to the script, and it used to exit 0. Nothing is downloaded --
            # the files may be partial -- but the record, if the box wrote
            # one, says how the run ended.
            _do_exit(FAILED_TO_RETRIEVE_EXIT_CODE, box_ip, session, False, run)

    except BrokenPipeError:
        # Pipeline downstream closed (e.g., lager python script.py | head).
        # Kill the remote process and exit. (See sigint_handler for why we
        # no longer POST /cache/clear here in v0.16.8.)
        kill_python(signal.SIGTERM)
        sys.exit(0)
    except OutputFormatNotSupported:
        click.secho('Response format not supported. Please upgrade lager-cli', fg='red', err=True)
        sys.exit(1)


def _should_watch_stdin_for_resume(watch_stdin_resume, callback):
    """Whether to spawn the Enter-to-resume stdin watcher for this run.

    The watcher is a daemon thread that blocks on ``sys.stdin.readline()`` with
    no shutdown path, so it must only start for a genuine interactive foreground
    run; otherwise it lingers and races whoever reads stdin next (a Textual TUI,
    a ``click.confirm`` prompt) for keystrokes.

    Gates:
      - ``watch_stdin_resume``: explicit caller opt-out (e.g. the Textual TUIs).
      - ``callback is None``:   streaming runs only; capture runs set a callback.
      - stdin is a tty:         a human is actually at the keyboard.
      - stdout not swapped out:  capture call sites wrap the run in
        ``redirect_stdout(StringIO())``, which reassigns ``sys.stdout``.
        Suppressing the watcher whenever stdout has been redirected stops those
        callers (``lager supply/battery/arm`` net validation, the power TUIs,
        webcam/debug net listing) from leaking a reader that steals input from a
        later TUI or confirm prompt. Piping stdout to another process does *not*
        reassign ``sys.stdout``, so Enter-to-resume still works for e.g.
        ``lager python script.py | tee``.
    """
    return (
        watch_stdin_resume
        and callback is None
        and sys.stdin.isatty()
        and sys.stdout is sys.__stdout__
    )


def _watch_stdin_for_resume(session, box_ip, process_id):
    """
    Daemon thread: each line typed on stdin (Enter) asks the box to resume a
    script paused at a lager.pause() breakpoint. Harmless no-op when the script
    is not currently paused (the box returns resumed=False).
    """
    try:
        while True:
            line = sys.stdin.readline()
            if not line:  # EOF (Ctrl+D)
                return
            try:
                session.continue_python(box_ip, process_id)
            except Exception:  # pylint: disable=broad-except
                pass
    except (ValueError, OSError):
        return


def _handle_continue(ctx, box_ip, process_id, session, dut_name):
    """Resume a script paused at a breakpoint, by process ID."""
    try:
        resp = session.continue_python(box_ip, process_id)
    except requests.exceptions.ConnectionError:
        click.secho(f'The box at {box_ip} did not answer', fg='red', err=True)
        ctx.exit(1)
    if resp.status_code >= 400:
        click.secho(f'Error: Box returned HTTP {resp.status_code}', fg='red', err=True)
        ctx.exit(1)
    body = json_object(resp)
    if body is None:
        click.secho(f'Error: The box at {box_ip} did not answer with a JSON object',
                    fg='red', err=True)
        ctx.exit(1)
    if body.get('resumed'):
        click.echo(f'Resumed {process_id}')
    else:
        box_label = dut_name or box_ip
        click.secho(f'No paused breakpoint found for {process_id} on {box_label}', fg='yellow', err=True)


def _handle_console(ctx, box_ip, process_id, session):
    """Connect to the interactive Python console of a paused script."""
    try:
        resp = session.breakpoint_status(box_ip, process_id)
    except requests.exceptions.ConnectionError:
        click.secho(f'The box at {box_ip} did not answer', fg='red', err=True)
        ctx.exit(1)
    if resp.status_code >= 400:
        click.secho(f'Error: Box returned HTTP {resp.status_code}', fg='red', err=True)
        ctx.exit(1)

    state = json_object(resp)
    if state is None:
        click.secho(f'Error: The box at {box_ip} did not answer with a JSON object',
                    fg='red', err=True)
        ctx.exit(1)
    if not state.get('paused'):
        click.secho(f'No script is paused at a breakpoint for {process_id}', fg='yellow', err=True)
        ctx.exit(1)
    port = state.get('console_port')
    if not port:
        click.secho('This breakpoint has no interactive console.', fg='yellow', err=True)
        click.secho('Call pause(..., interactive=True) to enable it.', err=True)
        ctx.exit(1)

    _proxy_console(ctx, box_ip, port)


def _proxy_console(ctx, host, port):
    """Bridge the local terminal to the box's interactive console socket."""
    try:
        sock = socket.create_connection((host, port), timeout=10)
    except OSError as exc:
        click.secho(f'The console at {host}:{port} did not answer ({exc})', fg='red', err=True)
        ctx.exit(1)

    click.echo('Connected to interactive console (Ctrl+D to disconnect)')
    # Incremental decoder buffers partial multibyte chars split across recv chunks.
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    try:
        while True:
            rlist, _w, _x = select.select([sock, sys.stdin], [], [])
            if sock in rlist:
                data = sock.recv(4096)
                if not data:
                    break
                sys.stdout.write(decoder.decode(data))
                sys.stdout.flush()
            if sys.stdin in rlist:
                line = sys.stdin.readline()
                if not line:  # Ctrl+D
                    break
                sock.sendall(line.encode('utf-8'))
    except (OSError, KeyboardInterrupt):
        pass
    finally:
        sock.close()
        click.echo('\nDisconnected from console')


def _handle_reattach(ctx, box_ip, process_id, session, dut_name):
    """
    Reattach to a detached process and stream its output.

    Ctrl+C kills the process (same as normal lager python).
    Ctrl+D detaches from the stream without killing the process.
    """
    try:
        resp = session.attach_python(box_ip, process_id)
    except requests.exceptions.ConnectionError:
        click.secho(f'The box at {box_ip} did not answer', fg='red', err=True)
        ctx.exit(1)
    except requests.exceptions.Timeout:
        click.secho(f'Connection to box at {box_ip} timed out', fg='red', err=True)
        ctx.exit(1)

    if resp.status_code == 404 or resp.status_code == 422:
        try:
            error_data = resp.json()
            click.secho(error_data.get('error', 'Process not found'), fg='red', err=True)
        except Exception:
            click.secho(f'Process not found: {process_id}', fg='red', err=True)
        ctx.exit(1)
    elif resp.status_code >= 400:
        click.secho(f'Error: Box returned HTTP {resp.status_code}', fg='red', err=True)
        ctx.exit(1)

    # Ctrl+C (or SIGTERM/SIGHUP) = kill the process, same as normal lager python
    kill_python = functools.partial(session.kill_python, box_ip, process_id)
    _install_stop_handlers(kill_python, box_ip)

    # Ctrl+D = detach (stdin EOF watcher thread)
    detached_by_user = False

    def watch_stdin_for_detach():
        nonlocal detached_by_user
        try:
            while True:
                line = sys.stdin.readline()
                if not line:  # EOF (Ctrl+D)
                    detached_by_user = True
                    click.echo('\nDetaching...')
                    resp.close()
                    return
                # Enter resumes a script paused at a breakpoint (no-op otherwise)
                try:
                    session.continue_python(box_ip, process_id)
                except Exception:  # pylint: disable=broad-except
                    pass
        except (ValueError, OSError):
            return

    if sys.stdin.isatty():
        stdin_thread = threading.Thread(target=watch_stdin_for_detach, daemon=True)
        stdin_thread.start()

    try:
        for (datatype, content) in stream_python_output(resp):
            if datatype == StreamDatatypes.EXIT:
                _restore_stop_handlers()
                code = normalize_exit_code(content)
                click.echo(f'Process exited with code {code}')
                sys.exit(code)
            elif datatype == StreamDatatypes.STDOUT:
                click.echo(content.decode("utf-8", errors="ignore"), nl=False)
            elif datatype == StreamDatatypes.STDERR:
                click.echo(content.decode("utf-8", errors="ignore"), nl=False, err=True)
            elif datatype == StreamDatatypes.OUTPUT:
                click.echo(content)
    except (BrokenPipeError, requests.exceptions.ChunkedEncodingError):
        pass
    except OutputFormatNotSupported:
        click.secho('Response format not supported. Please upgrade lager-cli', fg='red', err=True)
        sys.exit(1)
    finally:
        _restore_stop_handlers()

    if detached_by_user:
        box_label = dut_name or box_ip
        click.echo(f'To reattach: lager python --reattach {process_id} --box {box_label}')
        click.echo(f'To kill: lager python --kill {process_id} --box {box_label}')


@click.command()
@click.pass_context
@click.argument('runnable', required=False, type=click.Path(exists=True))
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option(
    '--env',
    multiple=True, type=EnvVarType(), help='Environment variable (FOO=BAR)')
@click.option(
    '--passenv',
    multiple=True, help='Environment variable to inherit')
@click.option('--kill', default=None, help='Kill a specific process by process ID')
@click.option('--kill-all', is_flag=True, default=False, help='Kill all running scripts')
@click.option('--download', is_flag=True, default=False,
              help='When the script finishes, copy every file it wrote to lager.output_dir() from the '
                   'box to this computer, with the run record beside them, into a new folder in the '
                   'current directory named after the run. The files are checked against the record. '
                   'Without --download nothing is saved on this computer: the box keeps the record of '
                   'every run (its most recent 500) either way.')
# Kept so existing command lines still parse. Downloads go into a new folder
# named after the run, so there is never a file to overwrite.
@click.option('--allow-overwrite', is_flag=True, default=False, hidden=True)
@click.option('--signal', 'signum', default='SIGTERM', type=_SIGNAL_CHOICES, help='Signal to use with --kill/--kill-all', show_default=True)
@click.option('--timeout', type=click.IntRange(min=0), default=0, required=False, help='Max runtime in seconds (0=no timeout). The box applies a ceiling and logs when it does; with --detach that ceiling does not apply.')
@click.option('--detach', '-d', is_flag=True, required=False, default=False, help='Detach')
@click.option('--port', '-p', multiple=True, help='Port forwarding (SRC_PORT[:DST_PORT][/PROTOCOL])', type=PortForwardType())
@click.option('--org', default=None, hidden=True)
@click.option('--add-file', type=click.Path(exists=True, dir_okay=False), multiple=True, help='File to upload with script')
@click.option('--reattach', default=None, help='Reattach to detached process by process ID')
@click.option('--continue', 'continue_', default=None, help='Resume a script paused at a breakpoint, by process ID')
@click.option('--console', default=None, help='Connect to the interactive console of a paused script, by process ID')
@click.option('--label', 'labels', multiple=True, metavar='KEY=VALUE', help='Tag the run record, e.g. --label execution=1234 (unverified; repeatable)')
@click.option('--pytest', 'use_pytest', is_flag=True, default=False,
              help='Run pytest over RUNNABLE (a test file or folder) on the box, with lager.testing loaded. '
                   'Each test becomes an entry in the run record, and junit.xml is written to the run\'s '
                   'output folder. Exit 0 = all passed, 12 = a bench fault, 1 = anything else. '
                   'ARGS go to pytest (put them after --).')
@click.option('--test-timeout', type=click.FloatRange(min=0), default=None,
              help='With --pytest: fail any test whose setup and body run longer than this many seconds.')
@click.argument('args', nargs=-1)
def python(ctx, runnable, box, env, passenv, kill, kill_all, download, allow_overwrite, signum, timeout, detach, port, org, add_file, reattach, continue_, console, labels, use_pytest, test_timeout, args):
    """Run Python script on box"""
    _default_sigpipe()
    # --download used to take the path of one file on the box. Now it is a
    # flag, so an old command line would hand that path to the script as an
    # argument, or try to run it. Say what changed instead.
    old_path = next((a for a in (runnable, *args) if download and isinstance(a, str)
                     and a.startswith(_OLD_DOWNLOAD_ROOTS)), None)
    if old_path:
        raise click.UsageError(
            f'--download no longer takes a path ({old_path}). Write the files to lager.output_dir() '
            f'in the script, and --download brings back all of them with the run record.')
    from ...box_storage import (
        resolve_and_validate_box,
        acquire_box_lock,
        get_lock_holder,
        heartbeat_holder,
        default_auto_holder_type,
        default_lock_wait_seconds,
        default_lock_ttl_seconds,
        default_heartbeat_interval,
    )

    # --kill, --kill-all, --reattach, --continue, --console are management ops: skip lock check
    skip_lock = bool(kill or kill_all or reattach or continue_ or console)

    # Resolve and validate the box name. We skip the legacy `_check_box_lock`
    # in `resolve_and_validate_box` when auto-locking is going to run anyway,
    # because acquire_box_lock does a richer collision dance (waits in CI).
    auto_lock_enabled = (
        not skip_lock
        and runnable is not None
        and not os.getenv('LAGER_AUTO_LOCK_DISABLE')
    )
    box_name = box
    box_ip = resolve_and_validate_box(
        ctx, box_name, _skip_lock_check=skip_lock or auto_lock_enabled,
    )

    if not runnable and not kill and not kill_all and not reattach and not continue_ and not console:
        raise click.UsageError('Please supply a RUNNABLE, --kill, --kill-all, --reattach, --continue, or --console option')

    if kill:
        session = ctx.obj.get_session_for_box(box_ip, box_name=box_name)
        signum_val = _get_signal_number(signum)
        resp = session.kill_python(box_ip, kill, signum_val)
        if resp.status_code == 422:
            try:
                error_data = resp.json()
                click.secho(error_data.get('error', 'Invalid request'), fg='red', err=True)
            except Exception:
                click.secho(f'Invalid process ID: {kill}', fg='red', err=True)
            ctx.exit(1)
        resp.raise_for_status()
        click.echo(f'Process {kill} killed')
        return

    if kill_all:
        session = ctx.obj.get_session_for_box(box_ip, box_name=box_name)
        signum_val = _get_signal_number(signum)
        resp = session.kill_python(box_ip, None, signum_val)
        resp.raise_for_status()
        click.echo('All processes killed')
        return

    if reattach:
        session = ctx.obj.get_session_for_box(box_ip, box_name=box_name)
        _handle_reattach(ctx, box_ip, reattach, session, box_name)
        return

    if continue_:
        session = ctx.obj.get_session_for_box(box_ip, box_name=box_name)
        _handle_continue(ctx, box_ip, continue_, session, box_name)
        return

    if console:
        session = ctx.obj.get_session_for_box(box_ip, box_name=box_name)
        _handle_console(ctx, box_ip, console, session)
        return

    labels = _run_record.parse_labels(labels)

    if test_timeout and not use_pytest:
        raise click.UsageError('--test-timeout needs --pytest')
    if use_pytest and not box_supports_pytest(box_ip):
        from ...errors import die
        die("this box's Lager does not support --pytest, and would run the files as a script "
            "instead. Update it with `lager update --box <BOX>`.", exit_code=1)

    # Pass the box name as an environment variable
    env = list(env) if env else []
    if box_name:
        env.append(f'LAGER_BOX={box_name}')

    box_label = box_name or box_ip
    should_release = False
    heartbeat = None
    holder = None

    if auto_lock_enabled:
        holder = get_lock_holder()
        # --detach still acquires with ttl_seconds=None. The box takes the
        # lock's lifetime over once it confirms it has (see
        # _detach_lock_handoff), and only then does the CLI arm a TTL. Arming
        # one up front would be a regression against any box too old to
        # heartbeat it: the lock would lapse under a job that is still running.
        ttl = None if detach else default_lock_ttl_seconds()
        wait_seconds = default_lock_wait_seconds()
        # holder_type is 'ci' under CI and 'ephemeral' otherwise — same
        # classification the admin commands use. --detach only changes the
        # TTL (eternal), not the type.
        state, lock_data = acquire_box_lock(
            box_ip,
            box_name,
            holder,
            holder_type=default_auto_holder_type(),
            ttl_seconds=ttl,
            wait_seconds=wait_seconds,
        )
        if state == 'acquired':
            _AUTO_LOCK_STATE.update({
                'active': True,
                'released': False,
                'box_ip': box_ip,
                'holder': holder,
                'box_label': box_label,
                'detach': bool(detach),
                # Offer the lock to the box, for a detached run only. Set here
                # and nowhere else: this is the ONLY branch in which the lock
                # is one we just acquired. `already_ours` below is a resumed
                # reservation carrying the same holder string, and handing that
                # one over would let a detached run silently end someone's
                # deliberate hold on the bench.
                'offer_to_box': bool(detach),
            })
            should_release = not detach
            if not detach and ttl is not None:
                heartbeat = _HeartbeatThread(
                    box_ip, heartbeat_holder(state, lock_data, holder),
                    default_heartbeat_interval(), ttl_seconds=ttl,
                )
                heartbeat.start()
        elif state == 'already_ours':
            # Pre-existing lock that is ours (see holder_is_ours). Do NOT
            # release on exit — for a `lager boxes lock` reservation that's the
            # whole guarantee, and for a leftover ephemeral lock the release is
            # the original holder's call. If the resumed lock carries a TTL
            # (leftover ephemeral, not a user reservation), heartbeat it so
            # it can't expire mid-run, under the holder string the box stored:
            # the only one it renews for.
            resumed_ttl = (lock_data or {}).get('ttl_seconds')
            if not detach and resumed_ttl is not None:
                heartbeat = _HeartbeatThread(
                    box_ip, heartbeat_holder(state, lock_data, holder),
                    default_heartbeat_interval(),
                    ttl_seconds=resumed_ttl,
                )
                heartbeat.start()
        # state == 'unreachable' -> no lock taken; the real command will
        # surface the connection failure when it tries to POST the script.

    try:
        run_python_internal(
            ctx, runnable, box_ip, env, passenv, False, download, allow_overwrite,
            signum, timeout, detach, port, org, args, add_file, dut_name=box_name,
            # Only --download brings anything to this computer; the box keeps
            # the record either way.
            labels=labels, save_run_record=download,
            runner=RUNNER_PYTEST if use_pytest else None, test_timeout=test_timeout,
        )
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if should_release:
            _auto_lock_release('python.finally')
