# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Debug net classes for embedded device debugging via Net API.

This module provides the DebugNet class for debug operations and a fallback
_NullDebug class when the debug module is not available.
"""
from __future__ import annotations

import contextlib
import os as _os

import logging

from .constants import NetType
from lager.exceptions import DebugBackendError

logger = logging.getLogger(__name__)


def _classified(exc):
    """Mark a flash / erase failure as a bench fault only when the probe failed.

    A ``DebugBackendError`` is a bench fault by default, so an uncaught one
    ends a ``lager python`` script with exit 12. A target that does not
    answer, an image that failed to program or did not read back, is not the
    bench: it may be the firmware the script just flashed. Those keep exit 1,
    as ``lager debug NET flash`` does (see ``lager.debug.failure``).
    """
    try:
        from lager.debug.failure import classify
        reason, bench = classify(str(exc))
        exc.reason = reason
        exc.bench_fault = bool(bench) or reason is None
    except Exception:  # pylint: disable=broad-except
        pass
    return exc


# Shared temp path the HTTP debug service writes OpenOCD configs to. DebugNet
# writes the same file on the in-box Python API path so OpenOCD
# (``-f /tmp/lager_openocd_user.cfg``) picks it up without changes. Keep in
# lockstep with ``OPENOCD_CONFIG_TEMP_PATH`` in ``box/lager/debug/service.py``.
#
# J-Link scripts are deliberately absent here: they are per net, resolved
# through ``api.script_path_for_net`` (issue #195). Per-connect OpenOCD cfg
# overrides are per net for the same reason and resolve through
# ``api.config_path_for_net`` -- see ``_connect_path_for``. Only the cfg
# materialised from the net record lands on the shared path below.
_OPENOCD_CONFIG_TEMP_PATH = '/tmp/lager_openocd_user.cfg'

_SHARED_PATH_FOR_SUFFIX = {
    '.cfg': _OPENOCD_CONFIG_TEMP_PATH,
}


def _target_path_for(suffix, net_name):
    """Where a materialised script/cfg for this net belongs, or None.

    J-Link scripts are per net (issue #195). OpenOCD cfgs stay on the shared
    path -- see materialise_user_script's docstring for why.
    """
    if suffix == '.JLinkScript':
        from lager.debug.api import script_path_for_net
        return script_path_for_net(net_name)
    return _SHARED_PATH_FOR_SUFFIX.get(suffix)


def _connect_path_for(suffix, net_name):
    """Where a **per-connect** override for *suffix* belongs, or None.

    Per net for both suffixes, deliberately. :func:`_target_path_for` is the
    net-record equivalent and keeps OpenOCD cfgs on the shared path that
    ``service.py`` also writes; a connect-time override must never touch that
    file. It is scoped to one session on one net, and a shared path would put
    it in front of every other net on the box -- issue #195 in its OpenOCD
    form.
    """
    from lager.debug.api import config_path_for_net, script_path_for_net
    if suffix == '.JLinkScript':
        return script_path_for_net(net_name)
    if suffix == '.cfg':
        return config_path_for_net(net_name)
    return None


def materialise_user_script(net_info, *, explicit_key, b64_key, suffix):
    """Decode an inline base64 script/cfg to the shared temp path.

    Resolution order:

    1. An explicit ``*_path`` field on the net record — the file is already
       on the box, just use it.
    2. A base64 blob under *b64_key* — decode and write to the shared temp
       path for *suffix*.
    3. None — no user override; the backend uses its built-in defaults.

    J-Link scripts are written **per net**. They used to go to a single shared
    path, justified by ``reset_device`` / ``read_memory`` internally calling
    ``api._get_script_file()``, which only checked that shared path. Those now
    take ``script_file=`` explicitly, so the constraint is gone -- and the
    caveat it forced ("two debug nets connecting concurrently will clobber the
    shared path") turned out to be the smaller half of the problem. The larger
    half: a script written for one net was picked up by operations on *any*
    net, and outlived the session that wrote it. See issue #195.

    OpenOCD cfgs from the **net record** stay on the shared path: the daemon
    reads its cfg once at startup, so a per-net path would not change which
    cfg a running daemon is using, OpenOCD is one-daemon-per-probe rather
    than per-net, and ``service.py`` writes the same file on the HTTP path.

    That reasoning covers this function only. A **per-connect** override
    (``DebugNet.connect(script=...)`` / ``openocd_config=``) is a different
    thing: it is scoped to one session on one net, ``connect`` is what
    launches the daemon that reads it, and it goes to a per-net path via
    :func:`_connect_path_for`. Putting those on the shared path would be
    issue #195 in its OpenOCD form.
    """
    import base64
    import os

    net = net_info or {}

    explicit = net.get(explicit_key)
    if isinstance(explicit, str) and explicit and os.path.exists(explicit):
        return explicit

    encoded = net.get(b64_key)
    if not isinstance(encoded, str) or not encoded.strip():
        return None

    target = _target_path_for(suffix, net.get('name'))
    if not target:
        return None
    try:
        with open(target, 'wb') as f:
            f.write(base64.b64decode(encoded))
        return target
    except Exception:  # noqa: BLE001 — surface as "no user cfg"
        return None


def _repoint_script(script, net_name=None, suffix='.JLinkScript'):
    """Copy a per-connect script/cfg override to this net's path for *suffix*.

    Unlike :func:`materialise_user_script`, an existing path is *not* returned
    as-is — its bytes are copied to **this net's** path, so every later
    operation on the net resolves the same file. It used to be copied to a path
    shared by all nets, which is issue #195.

    Args:
        script: path to a file already on the box, OR a base64-encoded blob,
            OR None/empty.
        net_name: the net the override is scoped to.
        suffix: ``'.JLinkScript'`` or ``'.cfg'`` — which backend's per-net
            path to write. Unknown suffixes are a no-op.

    Returns:
        This net's path when the override was materialised, else None —
        the caller leaves the previously materialised file in place.

    Never raises: empty, missing-path, or undecodable input is a no-op. The
    path-existence check runs first so a real path is never misread as
    base64; ``validate=True`` keeps a typo'd path (whose ``.`` is outside the
    base64 alphabet) from "decoding" into garbage and clobbering the shared
    script. Two nets no longer clobber each other; two concurrent connects on
    the SAME net still do, which is inherent to one script per net.
    """
    import base64
    import os

    if not isinstance(script, str) or not script.strip():
        return None
    try:
        if os.path.exists(script):
            with open(script, 'rb') as f:
                data = f.read()
        else:
            data = base64.b64decode(script, validate=True)
        if not data:
            return None
        target = _connect_path_for(suffix, net_name)
        if not target:
            return None
        with open(target, 'wb') as f:
            f.write(data)
        return target
    except Exception:  # noqa: BLE001 — bad override leaves the current script in place
        return None


def openocd_speed_ladder(requested):
    """Speed-fallback ladder for OpenOCD connect attempts.

    Mirrors ``connect_jlink``'s strategy (``debug/api.py``): try the
    requested speed first, then progressively slower fallbacks. Returned
    list always starts with *requested* and de-duplicates while preserving
    order.

    Rationale: the J-Link CLI does its own internal speed ladder during
    ``connect``, so the J-Link path gets retries "for free". OpenOCD's
    ``adapter speed`` is set once at daemon startup with no built-in
    fallback, so we have to wrap the launch in our own loop to keep the
    ``DebugNet.connect()`` UX symmetric.

    Heuristics:

    * ``'adaptive'`` -> ``['adaptive', '4000', '1000', '500', '100']``
    * speed > 1000  -> ``[requested, '1000', '500', '100']``
    * speed > 500   -> ``[requested, '500', '100']``
    * speed > 100   -> ``[requested, '100']``
    * speed <= 100  -> ``[requested]``  (already conservative)
    * Non-numeric, non-'adaptive' input is returned as a single-element
      list so the caller still gets one attempt instead of an exception.
    """
    if requested == 'adaptive':
        attempts = ['adaptive', '4000', '1000', '500', '100']
    else:
        try:
            n = int(requested)
        except (TypeError, ValueError):
            return [requested]
        requested_str = str(n)
        if n > 1000:
            attempts = [requested_str, '1000', '500', '100']
        elif n > 500:
            attempts = [requested_str, '500', '100']
        elif n > 100:
            attempts = [requested_str, '100']
        else:
            attempts = [requested_str]
    seen = set()
    return [s for s in attempts if not (s in seen or seen.add(s))]


def allocate_probe_slot(serial, get_nets_cache_fn=None, parse_probe_serial_fn=None,
                        compute_slot_fn=None):
    """Pick a probe's slot index using the shared NetsCache.

    Mirrors ``service._resolve_probe``: probes share the slot pool keyed by
    USB serial so concurrent debug nets on the same box get distinct
    GDB/TCL/RTT port windows.

    Returns 0 when any of the following hold (in priority order):

    * ``serial`` is falsy (legacy single-probe path),
    * ``lager.cache`` isn't importable (tests / minimal envs),
    * any unexpected error happens while walking the cache (defensive —
      a slot-allocator failure must never block a debug session).

    The injectable ``*_fn`` arguments exist so tests can substitute their
    own implementations without monkeypatching globals.
    """
    if not serial:
        return 0
    if get_nets_cache_fn is None:
        try:
            from ..cache import get_nets_cache as get_nets_cache_fn  # type: ignore
        except Exception:
            return 0
    if parse_probe_serial_fn is None or compute_slot_fn is None:
        try:
            from ..debug.probes import (
                parse_probe_serial as _parse_probe_serial,
                compute_slot as _compute_slot,
            )
            parse_probe_serial_fn = parse_probe_serial_fn or _parse_probe_serial
            compute_slot_fn = compute_slot_fn or _compute_slot
        except Exception:
            return 0
    try:
        all_serials = []
        for n in get_nets_cache_fn().get_nets():
            if not isinstance(n, dict) or n.get('role') != 'debug':
                continue
            s = parse_probe_serial_fn(n.get('address'))
            if s:
                all_serials.append(s)
        return compute_slot_fn(serial, all_serials)
    except Exception:  # noqa: BLE001 — slot=0 is always safe
        return 0


#: Where ``cargo install`` drops binaries inside the box container. Kept in
#: sync with CARGO_HOME in box/lager/docker/box.Dockerfile so we can find
#: ``defmt-print`` even when PATH wasn't exported into the calling shell.
_CARGO_BIN_DIR = '/opt/rust/cargo/bin'


def _resolve_defmt_print(explicit=None):
    """Locate the ``defmt-print`` binary on the box.

    Resolution order: an explicit path/name the caller passed, then ``PATH``
    (``shutil.which``), then the well-known cargo bin dir the box image
    installs into. Returns the resolved path, or ``None`` when it can't be
    found so callers can raise a single actionable error.
    """
    import os
    import shutil

    if explicit:
        if os.path.isabs(explicit):
            return explicit if os.path.exists(explicit) else None
        return shutil.which(explicit)

    found = shutil.which('defmt-print')
    if found:
        return found

    candidate = os.path.join(_CARGO_BIN_DIR, 'defmt-print')
    return candidate if os.path.exists(candidate) else None



def _policy_gated(action):
    """Check the bench policy (and, for flash and erase, ``allow_destructive``)
    before a debug operation run from inside a script.

    Advisory: this runs in the script's own process, which could skip it by
    driving the probe directly. The debug service on the box enforces the
    same rules for every request that goes through it.
    """
    import functools

    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            from lager import policy, safety
            net_info = dict(getattr(self, '_net_info', None) or {})
            net_info.setdefault('name', getattr(self, 'name', None))
            policy.check(safety.resolve_net_name(net_info, action), action)
            if action in ('flash', 'erase'):
                safety.check_destructive(net_info, action)
            return method(self, *args, **kwargs)
        return wrapper
    return decorate

class _DefmtRtt:
    """Decode a raw RTT stream through ``defmt-print`` and surface log lines.

    Wraps any backend RTT session (the J-Link ``RTT`` or the OpenOCD
    ``_OpenOcdRtt`` — both expose ``read_some(timeout)`` and context-manager
    semantics) and pipes its raw bytes through ``defmt-print -e <elf>``. The
    matching firmware ELF is required: defmt frames are a compressed binary
    format and cannot be decoded without the symbol metadata in the ELF.

    Two daemon threads do the work while you call :meth:`read_line`:

    * a *pump* thread copies raw RTT bytes into ``defmt-print``'s stdin, and
    * a *reader* thread reads decoded text lines from its stdout into a queue.

    Usage mirrors :meth:`DebugNet.rtt` but yields decoded ``str`` lines::

        with dbg.rtt_defmt(elf="build/app.elf") as logs:
            line = logs.read_line(timeout=1.0)   # decoded str, or None
            for line in logs:                     # stream until the session ends
                ...
    """

    _SENTINEL = object()

    def __init__(self, rtt_session, elf, *, defmt_print_bin=None,
                 read_timeout=0.5):
        self._rtt = rtt_session
        self._elf = elf
        self._defmt_print_bin = defmt_print_bin
        self._read_timeout = read_timeout

        self._session = None
        self._proc = None
        self._pump_thread = None
        self._reader_thread = None
        self._stop = None
        self._lines = None
        self._closed = False

    def __enter__(self):
        import os
        import queue
        import subprocess
        import threading

        if not self._elf or not os.path.exists(self._elf):
            raise FileNotFoundError(
                f"defmt ELF not found: {self._elf!r}. Pass the path to the "
                f"exact firmware ELF flashed on the DUT (defmt frames can't be "
                f"decoded without it)."
            )

        bin_path = _resolve_defmt_print(self._defmt_print_bin)
        if not bin_path:
            raise DebugBackendError(
                "defmt-print not found on this box. It ships in the Lager box "
                "image; if it's missing, install it with "
                "`cargo install defmt-print` or add `defmt-print` to "
                "cargo_packages in your box config."
            )

        self._stop = threading.Event()
        self._lines = queue.Queue()

        # Open the underlying RTT session first — if the probe isn't connected
        # this raises before we spawn anything to clean up.
        self._session = self._rtt.__enter__()

        try:
            self._proc = subprocess.Popen(
                [bin_path, '-e', self._elf],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            self._rtt.__exit__(None, None, None)
            raise

        self._pump_thread = threading.Thread(
            target=self._pump, name='defmt-rtt-pump', daemon=True,
        )
        self._reader_thread = threading.Thread(
            target=self._reader, name='defmt-rtt-reader', daemon=True,
        )
        self._pump_thread.start()
        self._reader_thread.start()
        return self

    def _pump(self):
        """Copy raw RTT bytes into defmt-print's stdin until stopped."""
        stdin = self._proc.stdin
        try:
            while not self._stop.is_set():
                data = self._session.read_some(timeout=self._read_timeout)
                if not data:
                    continue
                try:
                    stdin.write(data)
                    stdin.flush()
                except (BrokenPipeError, ValueError, OSError):
                    break  # defmt-print exited / stdin closed
        finally:
            try:
                stdin.close()
            except (BrokenPipeError, OSError):
                pass

    def _reader(self):
        """Read decoded lines from defmt-print's stdout into the queue."""
        stdout = self._proc.stdout
        try:
            for raw in iter(stdout.readline, b''):
                self._lines.put(raw.decode('utf-8', errors='replace').rstrip('\n'))
        finally:
            self._lines.put(self._SENTINEL)

    def read_line(self, timeout=None):
        """Return the next decoded log line (str), or None on timeout/EOF.

        ``timeout`` is in seconds; ``None`` blocks until a line is available
        or the stream ends. Returns ``None`` once ``defmt-print`` has exited
        and all buffered lines have been drained.
        """
        import queue
        if self._lines is None:
            return None
        try:
            item = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is self._SENTINEL:
            self._closed = True
            return None
        return item

    def write(self, data):
        """Send *data* to the target's RTT down-channel. Returns bytes written.

        Decoding is one-way — ``defmt-print`` sits on the up-channel only — so
        this goes straight to the underlying session, bypassing it. Safe to call
        while lines are being decoded: both directions share one TCP socket, the
        pump thread only ever reads from it, and a send in the opposite
        direction does not disturb an in-flight recv.

        Accepts bytes or str. Requires the firmware to declare an RTT *down*
        buffer on this channel; ``defmt-rtt`` alone only sets up the up buffer,
        and a target without a down buffer silently discards what it is sent.
        """
        session = self._session
        if session is None:
            raise RuntimeError(
                "RTT session is not open: call write() inside the "
                "`with dbg.rtt_defmt(...) as logs:` block."
            )
        return session.write(data)

    def __iter__(self):
        """Yield decoded lines until the defmt-print stream ends."""
        while True:
            line = self.read_line(timeout=None)
            if line is None and self._closed:
                return
            if line is not None:
                yield line

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._stop is not None:
            self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001 — never let teardown raise
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        for t in (self._pump_thread, self._reader_thread):
            if t is not None:
                t.join(timeout=2)
        # Tear down the underlying RTT session last so the pump thread has
        # already stopped reading from it.
        try:
            return self._rtt.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._proc = None
            # Drop the session so a stray write() after teardown raises instead
            # of silently reopening the telnet port: both backends' write()
            # reconnects when the socket is gone, which would reclaim the port
            # we just released and leave it held with nothing reading it.
            self._session = None


# -------- _NullDebug fallback (always defined for imports) --------
class RttTimeout(TimeoutError):
    """:meth:`RttSession.read_until` saw no match in time. ``text`` holds what arrived."""

    def __init__(self, message, text):
        super().__init__(message)
        self.text = text


class RttSession:
    """What :meth:`DebugNet.rtt` returns: the backend's RTT session, plus two things.

    * The RTT telnet port takes one client. If a console capture
      (``lager console NET:rtt0``) reads this channel, it is paused on enter
      and resumed on exit, as ``UARTNet.connect()`` does for a UART capture.
    * :meth:`read_until` waits for a pattern in the text that arrives.

    Every other attribute (``read_some``, ``write``, ...) is the backend
    session's own.
    """

    #: Most text :meth:`read_until` keeps while it waits for a match.
    MATCH_WINDOW = 64 * 1024

    def __init__(self, inner, console_name):
        self._inner = inner
        self._console_name = console_name
        self._lease = None
        self._text = ''
        self._decoder = None

    def __enter__(self):
        from lager.protocols.uart import console_client
        self._lease = console_client.pause_capture(
            self._console_name, reason=f'dbg.rtt() pid {_os.getpid()}')
        try:
            self._inner.__enter__()
        except BaseException:
            self._release()
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return self._inner.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._release()

    def _release(self):
        lease, self._lease = self._lease, None
        if lease:
            from lager.protocols.uart import console_client
            console_client.resume_capture(self._console_name, lease)

    def __getattr__(self, name):
        # Only reached for attributes this class does not define.
        return getattr(self._inner, name)

    def read_until(self, pattern, timeout=10.0):
        """Read until *pattern* (a regex or compiled pattern) matches; return the match.

        Matches against the text received by this call and earlier
        ``read_until`` calls, decoded as UTF-8. The text up to the end of the
        match is consumed, so the next call starts after it. Raises
        :class:`RttTimeout` (a ``TimeoutError``) with the text received when
        *timeout* seconds pass without a match.
        """
        import codecs
        import re as _re
        import time as _time
        rx = pattern if hasattr(pattern, 'search') else _re.compile(pattern)
        if self._decoder is None:
            self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        deadline = _time.monotonic() + max(0.0, float(timeout))
        while True:
            m = rx.search(self._text)
            if m:
                self._text = self._text[m.end():]
                return m
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                raise RttTimeout(
                    f'no match for {rx.pattern!r} within {timeout} s', self._text)
            data = self._inner.read_some(timeout=min(remaining, 0.25))
            if data:
                self._text = (self._text + self._decoder.decode(data))[-self.MATCH_WINDOW:]


class _NullDebug:
    """Fallback debug class when debug module is not available."""
    def __init__(self, name, net_info=None):
        self.name = name
        self.type = NetType.Debug
    def __enter__(self): return self
    def __exit__(self, *exc): return False
    def __call__(self, *a, **k): return self
    def log(self, *a, **k): pass
    def connect(self, *a, **k): raise DebugBackendError("Debug module not available")
    def disconnect(self, *a, **k): raise DebugBackendError("Debug module not available")
    def reset(self, *a, **k): raise DebugBackendError("Debug module not available")
    def halt(self, *a, **k): raise DebugBackendError("Debug module not available")
    def flash(self, *a, **k): raise DebugBackendError("Debug module not available")
    def erase(self, *a, **k): raise DebugBackendError("Debug module not available")
    def status(self, *a, **k): raise DebugBackendError("Debug module not available")
    def read_memory(self, *a, **k): raise DebugBackendError("Debug module not available")
    def rtt(self, *a, **k): raise DebugBackendError("Debug module not available")
    def rtt_defmt(self, *a, **k): raise DebugBackendError("Debug module not available")
    def console(self, *a, **k): raise DebugBackendError("Debug module not available")


def _drain(steps):
    """(joined output, return value) of a J-Link flash or erase generator.

    ``flash_device`` and ``chip_erase`` return the line showing the probe did
    nothing as their generator return value, which a ``for`` loop or a
    ``join`` drops.
    """
    steps = iter(steps)
    lines = []
    while True:
        try:
            lines.append(next(steps))
        except StopIteration as done:
            return '\n'.join(str(line) for line in lines), done.value


# -------- optional debug import (never crash if lager.debug is missing) --------
try:
    from ..debug import (
        connect_jlink,
        disconnect,
        reset_device,
        flash_device,
        chip_erase,
        erase_flash,
        get_jlink_status,
        get_jlink_gdbserver_status,
        read_memory as debug_read_memory,
        RTT,
        DebugError,
        JLinkNotRunning,
        start_openocd_gdbserver,
        stop_openocd,
        get_openocd_status,
        OpenOcdRpc,
        OpenOcdRpcError,
    )
    from ..debug.openocd_flash import (
        ERASE_RPC_TIMEOUT_S,
        FLASH_RPC_TIMEOUT_S,
        erase_target,
        flash_target,
    )
    from ..debug.probes import (
        is_da1469x,
        resolve_serial_from_net,
        resolve_backend,
        gdb_port_for_slot,
        rtt_port_for_slot,
        openocd_telnet_port_for_slot,
        openocd_tcl_port_for_slot,
        parse_device_field,
        parse_probe_serial,
        compute_slot,
        sniff_script_backend,
        BACKEND_JLINK,
        BACKEND_OPENOCD,
    )

    class _OpenOcdRtt:
        """RTT context manager for OpenOCD probes — mirrors ``lager.debug.RTT``.

        OpenOCD's ``rtt server start <port> <channel>`` binds a TCP listener
        that emits raw RTT bytes (no SEGGER banner), so the read/write
        interface here is identical to the J-Link RTT class — just with the
        OpenOCD-specific setup at __enter__.
        """

        def __init__(self, *, channel, rtt_telnet_port, tcl_port,
                     search_addr=None, search_size=None,
                     reconnect=True, reconnect_timeout=30.0):
            """Construct an OpenOCD RTT session.

            Note: the J-Link ``RTT`` class accepts a ``chunk_size`` knob
            that bounds each ``read_some`` call. OpenOCD's ``rtt server``
            streams continuously over TCP and we read whatever
            ``socket.recv(4096)`` returns, so ``chunk_size`` has no
            equivalent here. ``DebugNet.rtt()`` silently drops the
            argument when dispatching to this backend.

            ``reconnect`` mirrors the J-Link ``RTT`` reader: if the rtt
            ``server`` socket drops (the OpenOCD daemon is force-restarted, or
            the rtt server is bounced), the reader transparently re-runs the
            ``rtt setup`` / ``rtt server start`` RPCs and re-attaches, bounded
            by ``reconnect_timeout``. OpenOCD keeps its daemon up across an
            ordinary ``flash()``/``reset()`` (unlike J-Link, which frees USB by
            restarting the gdbserver), so this path rarely fires — it exists for
            parity and robustness. The re-attach only succeeds while the daemon
            answers RPC; it never *starts* a daemon, so it can't disturb a
            DA1469x left intentionally down by its flash.
            """
            self.channel = channel
            self._port = rtt_telnet_port + channel
            self._tcl_port = tcl_port
            self._search_addr = search_addr if search_addr is not None else 0x20000000
            self._search_size = search_size if search_size is not None else 0x10000
            self._socket = None
            self._reconnect = reconnect
            self._reconnect_timeout = reconnect_timeout

        def _setup_and_connect(self, *, attempts=10, raise_on_fail=False):
            """Run the rtt setup RPCs and connect the TCP socket.

            Returns True on success. On failure either raises (initial enter)
            or returns False (reconnect path), so the caller can back off.
            """
            import socket
            import time as _time

            try:
                rpc = OpenOcdRpc(port=self._tcl_port)
                rpc.rtt_setup(search_addr=self._search_addr, search_size=self._search_size)
                rpc.rtt_start()
                try:
                    rpc.rtt_server_stop(self._port)
                except OpenOcdRpcError:
                    pass  # Server wasn't running yet — fine.
                rpc.rtt_server_start(self._port, channel=self.channel)
            except (OpenOcdRpcError, OSError) as exc:
                if raise_on_fail:
                    raise DebugBackendError(f'OpenOCD RTT setup failed: {exc}') from exc
                return False

            last_err = None
            for _ in range(attempts):
                try:
                    self._socket = socket.create_connection(('127.0.0.1', self._port), timeout=2.0)
                    return True
                except OSError as exc:
                    last_err = exc
                    _time.sleep(0.2)
            if raise_on_fail:
                raise DebugBackendError(
                    f'Failed to connect to OpenOCD RTT port {self._port}: {last_err}'
                )
            return False

        def __enter__(self):
            self._setup_and_connect(raise_on_fail=True)
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            self._close_socket()
            return False

        def _close_socket(self):
            if self._socket:
                try:
                    self._socket.close()
                except OSError:
                    pass
                self._socket = None

        def _try_reconnect(self):
            """Bounded re-attach after the rtt server socket drops.

            Re-runs the setup RPCs and reconnects, retrying with backoff until
            ``reconnect_timeout`` elapses. Returns True once re-attached. The
            setup RPC fails fast while the daemon is down, so a genuinely-dead
            daemon just burns the deadline rather than hanging.
            """
            import time as _time
            if not self._reconnect:
                return False
            deadline = _time.time() + self._reconnect_timeout
            while _time.time() < deadline:
                if self._setup_and_connect(attempts=2):
                    return True
                _time.sleep(0.5)
            return False

        def read_some(self, timeout=1.0):
            import select
            import time as _time
            if not self._socket:
                if not self._try_reconnect():
                    if self._reconnect:
                        _time.sleep(min(timeout, 0.2))
                    return None
            ready = select.select([self._socket], [], [], timeout)
            if not ready[0]:
                return None
            try:
                data = self._socket.recv(4096)
            except OSError:
                self._close_socket()
                return None
            if not data:
                # EOF: the rtt server socket dropped. Re-attach on the next call.
                self._close_socket()
                return None
            return data

        def write(self, data):
            if not self._socket and not self._try_reconnect():
                raise DebugBackendError('RTT not connected')
            if isinstance(data, str):
                data = data.encode('utf-8')
            return self._socket.send(data)

    class DebugNet:
        """Wrapper for debug operations via Net API.

        Dispatches each operation to either the J-Link or OpenOCD backend
        depending on the probe's USB VID. The public surface is identical
        across backends so scripts written against ``Net.get(..., NetType.Debug)``
        keep working when you swap a J-Link probe for an ST-Link.
        """

        def __init__(self, name, net_info):
            self.name = name
            self.type = NetType.Debug
            self._net_info = net_info
            instrument = net_info.get('instrument', '').lower()
            device = net_info.get('channel') or net_info.get('pin')
            if not device:
                raise ValueError(
                    f"Debug net '{name}' has no device type configured. "
                    f"Please specify a target device (e.g., 'NRF52840_XXAA', 'STM32F446RE') "
                    f"when creating the debug net."
                )
            # ``device`` may carry an ``@<channel>`` suffix for multi-channel
            # FTDI adapters (e.g. ``STM32F4x@A``). Split so the target name
            # passed to OpenOCD's target.cfg lookup is clean, and remember the
            # channel for OpenOCD's ``ftdi channel`` command. The suffix is
            # ignored on non-FTDI backends — J-Link and ST-Link probes ignore
            # the parsed channel.
            parsed_device, parsed_channel = parse_device_field(device)
            self.device = parsed_device
            # Net-level ``probe_channel`` explicitly overrides the @suffix.
            explicit_channel = net_info.get('probe_channel')
            if explicit_channel is None:
                self.probe_channel = parsed_channel
            else:
                try:
                    self.probe_channel = int(explicit_channel)
                except (TypeError, ValueError):
                    self.probe_channel = parsed_channel
            self.speed = '4000'  # default speed
            self.transport = 'SWD'  # default transport
            self.backend = resolve_backend(net_info)
            self.serial = resolve_serial_from_net(net_info)
            # Slot allocation mirrors the HTTP service path
            # (``service._resolve_probe``): probes share the slot pool keyed
            # by USB serial so concurrent debug nets running on the same box
            # get distinct GDB/TCL/RTT port windows instead of colliding on
            # slot-0 ports. Falls back to slot 0 for nets without a parseable
            # serial or when the cache isn't reachable (preserves
            # single-probe legacy behaviour).
            self.slot = allocate_probe_slot(self.serial)
            self.gdb_port = gdb_port_for_slot(self.slot)
            self.rtt_telnet_port = rtt_port_for_slot(self.slot)
            self.openocd_telnet_port = openocd_telnet_port_for_slot(self.slot)
            self.openocd_tcl_port = openocd_tcl_port_for_slot(self.slot)
            # Materialise the user-supplied debug scripts to disk so the
            # underlying backends can ``-f`` / ``-JLinkScriptFile`` them. The
            # CLI stores them as base64-encoded content on the net record
            # (``openocd_config`` / ``jlink_script``); an explicit
            # ``*_path`` field wins when the file is already on the box.
            self._openocd_config_path = materialise_user_script(
                net_info,
                explicit_key='openocd_config_path',
                b64_key='openocd_config',
                suffix='.cfg',
            )
            self._jlink_script_path = materialise_user_script(
                net_info,
                explicit_key='jlink_script_path',
                b64_key='jlink_script',
                suffix='.JLinkScript',
            )
            # A per-connect OpenOCD cfg override, kept for the session like
            # ``_jlink_script_path`` so a relaunch (``force=True``, the
            # self-heal's reconnect) does not fall back to the net's cfg.
            # ``disconnect`` drops it.
            self._openocd_config_override = None

        # ---- OpenOCD helpers (in-process Python API) ------------------------

        def _openocd_rpc(self, timeout=10.0):
            # ``device=`` lets the RPC layer refuse a generic ``program``
            # for a part it cannot flash, should anything bypass the
            # ``openocd_flash`` dispatch that flash()/erase() use.
            return OpenOcdRpc(
                port=self.openocd_tcl_port, timeout=timeout, device=self.device,
            )

        def _ensure_openocd_running(self):
            if not get_openocd_status(serial=self.serial)['running']:
                raise RuntimeError(
                    f"OpenOCD is not running for debug net '{self.name}'. Call connect() first."
                )

        def _is_da1469x(self):
            """The shared family predicate (``lager.debug.probes.is_da1469x``),
            so this class and the HTTP service cannot disagree about what
            counts as a DA1469x."""
            return is_da1469x(self.device)

        def _self_heal(self, op, *, retries=2, backoff=0.5):
            """Run a debug op with bounded self-heal. Backend-agnostic.

            ``reset`` / ``erase`` / ``read_memory`` fail the instant no server is
            reachable — for J-Link the instant neither PID regime reports one
            (the brief settling window right after ``flash()`` restarts the
            gdbserver, or a flaky link); for OpenOCD when the daemon isn't up. A
            human running discrete CLI commands never hits this (they *are* the
            retry layer); a script firing ``reset()`` microseconds after
            ``flash()`` does. So the resilience lives in the API for both
            backends.

            Regression guards (critical):

            * We NEVER restart a server that is already running — that would tear
              down a live RTT session (Issue 1). We only call
              ``connect(ignore_if_connected=True)`` when ``status()`` shows
              nothing running, and that path is a no-op when a server is up (both
              ``connect_jlink`` and the OpenOCD branch return early), so an
              attached RTT reader is left untouched across the retry.

            * For **DA1469x** we retry but do NOT auto-(re)start a server. Its
              ``flash()`` deliberately leaves the server down (a Commander/loader
              software-reset, not a restart) and the documented flow is an
              explicit, *halt-aware* reconnect — auto-starting an unhalted server
              here risks silent QSPI-XIP garbage reads (see CLI ``memrd``
              auto-halt) or a frozen attach. So on DA1469x a genuinely-down
              server still surfaces the original error, exactly as before.
            """
            import time

            if self.backend == BACKEND_OPENOCD:
                # OpenOCD signals "not connected" as RuntimeError
                # (_ensure_openocd_running) and RPC faults as OpenOcdRpcError.
                transient = (RuntimeError, OpenOcdRpcError)
            else:
                # JLinkNotRunning is a subclass of DebugError; read_memory also
                # wraps genuine failures as DebugError (safe to retry, bounded).
                transient = (DebugError,)

            is_da1469 = self._is_da1469x()

            last_exc = None
            for attempt in range(retries + 1):
                try:
                    return op()
                except transient as exc:
                    last_exc = exc
                    if attempt == retries:
                        break
                    if not is_da1469:
                        try:
                            if not self.status().get('running'):
                                self.connect(ignore_if_connected=True)
                        except Exception:  # noqa: BLE001 — surface the original op error
                            pass
                    time.sleep(backoff * (attempt + 1))
            raise last_exc

        def _classify_override(self, script):
            """Which backend *script* is for, or this net's own when unreadable.

            Returns this net's backend for input :func:`_repoint_script` will
            no-op on anyway (a path that isn't on the box and isn't valid
            base64) — that keeps ``connect``'s long-standing "invalid override
            is ignored" contract instead of turning a typo into a raise.

            Raises ``ValueError`` when the input IS readable but the sniff
            can't classify it. That case is not a typo; it is a real script
            about to be routed by a guess.
            """
            import base64
            import os

            filename, content = '', b''
            if os.path.exists(script):
                filename = script
                try:
                    with open(script, 'rb') as f:
                        content = f.read(4096)
                except OSError:
                    return self.backend
            else:
                try:
                    content = base64.b64decode(script, validate=True)[:4096]
                except Exception:  # noqa: BLE001 — neither a path nor base64
                    return self.backend
                if not content:
                    return self.backend

            backend = sniff_script_backend(filename, content)
            if backend is None:
                raise ValueError(
                    f"Could not tell whether the script passed to debug net "
                    f"'{self.name}' is a J-Link .JLinkScript or an OpenOCD "
                    f".cfg. Give it a recognised extension "
                    f"(.JLinkScript / .cfg / .tcl), or pass it as "
                    f"openocd_config= to say it is an OpenOCD config."
                )
            return backend

        def _route_connect_overrides(self, script, openocd_config,
                                     jlink_script=None):
            """Materialise per-connect overrides; return the cfg to launch with.

            ``script`` is polymorphic (see :meth:`connect`) and is routed to
            whichever backend it turns out to be for. ``openocd_config`` and
            ``jlink_script`` are the explicit per-backend forms and win over
            it — they skip the sniff entirely, which is the way through when
            a blob's format cannot be determined from its content.

            Both land on per-net paths (:func:`_connect_path_for`), never the
            box-wide cfg the net record and the HTTP debug service share, so
            an in-process override cannot leak onto another net.
            """
            cfg_path = self._openocd_config_override or self._openocd_config_path

            if script:
                script_backend = self._classify_override(script)
                if script_backend != self.backend:
                    raise ValueError(
                        f"debug net '{self.name}' uses the {self.backend} "
                        f"backend, but the script passed to connect() is a "
                        f"{script_backend} script. The two formats are not "
                        f"interchangeable — {self.backend} cannot execute it."
                    )
                if script_backend == BACKEND_OPENOCD:
                    new_cfg = _repoint_script(script, self.name, '.cfg')
                    if new_cfg:
                        cfg_path = self._openocd_config_override = new_cfg
                else:
                    new_script = _repoint_script(
                        script, self.name, '.JLinkScript')
                    if new_script:
                        self._jlink_script_path = new_script

            if openocd_config:
                if self.backend != BACKEND_OPENOCD:
                    raise ValueError(
                        f"openocd_config is OpenOCD-only, and debug net "
                        f"'{self.name}' uses the {self.backend} backend. "
                        f"Pass a .JLinkScript as script= instead."
                    )
                new_cfg = _repoint_script(openocd_config, self.name, '.cfg')
                if new_cfg:
                    cfg_path = self._openocd_config_override = new_cfg

            if jlink_script:
                if self.backend == BACKEND_OPENOCD:
                    raise ValueError(
                        f"jlink_script is J-Link-only, and debug net "
                        f"'{self.name}' uses the OpenOCD backend. Pass a "
                        f".cfg as openocd_config= instead."
                    )
                new_script = _repoint_script(
                    jlink_script, self.name, '.JLinkScript')
                if new_script:
                    self._jlink_script_path = new_script

            return cfg_path

        # ---- Public API -----------------------------------------------------

        def connect(self, speed=None, transport=None, *,
                    force=False, ignore_if_connected=False, script=None,
                    openocd_config=None, jlink_script=None, halt=False):
            """Start the gdbserver for this probe.

            Backend chosen automatically from the probe VID (or net's
            explicit ``debug_backend``). Behaviour is symmetric across
            backends:

            * ``force=True``: stop any running gdbserver for this probe
              and start fresh.
            * ``ignore_if_connected=True``: if a gdbserver is already
              running for this probe, return its status dict without
              touching it.
            * Default (neither flag): raise ``RuntimeError`` (OpenOCD) or
              ``JLinkAlreadyRunningError`` (J-Link) when a gdbserver is
              already up — matches the behaviour of the underlying
              ``connect_jlink``.

            On OpenOCD, ``connect`` walks a speed-fallback ladder
            (:func:`openocd_speed_ladder`) so a flaky link doesn't
            immediately bomb out at the requested clock — same UX as
            ``connect_jlink``, which has the equivalent ladder baked into
            ``debug/api.py``.

            ``script`` is a per-connect debug-script override — a path on
            the box or a base64 blob — copied to **this net's** path for the
            format it turns out to be, so ``flash``/``reset``/``read_memory``
            all pick it up immediately (they take it explicitly).

            It works on **both** backends. The two formats are not
            interchangeable (a ``.JLinkScript`` is executed by the J-Link
            DLL; an OpenOCD ``.cfg`` is TCL read by the daemon), so the
            override is classified by
            :func:`~lager.debug.probes.sniff_script_backend` and routed to
            whichever one it is — the same extension-then-content rule
            ``lager nets set-script`` applies. Handing a net a script for the
            *other* backend raises ``ValueError`` rather than running the
            target under an attach sequence nobody asked for; so does a blob
            the sniff cannot classify. Use ``openocd_config`` (or a
            recognised file extension) to say which one explicitly.

            ``openocd_config`` and ``jlink_script`` are the unambiguous
            per-backend forms of the same thing, and win over ``script`` when
            both are given. They exist because a base64 blob has no filename
            to sniff, and the content markers do not catch everything --
            notably ``void InitTarget(void)`` and ``JLINK_ExecCommand``, the
            two commonest J-Link forms, are not among them (see
            ``test/unit/box/test_script_backend_sniff.py``). A blob that
            trips that gap raises rather than routing on a guess; pass it as
            ``jlink_script`` and the sniff is skipped entirely.

            An OpenOCD override must be a **complete** cfg, not a fragment.
            It is applied after the interface and target configs but the
            launch line still carries lager's own ``-c 'ftdi channel N'``
            whenever the net has a probe channel, and that command is not
            recognised unless a cfg has selected the ftdi adapter driver. A
            cfg holding only, say, ``adapter speed 1000`` therefore dies at
            startup with ``invalid command name "ftdi"``.

            Either override is scoped to this net and this session: it goes
            to a per-net path, never the box-wide cfg the net record and the
            HTTP debug service share, and ``disconnect`` clears it. An
            already-running gdbserver only adopts a new override on a
            relaunch — pass ``force=True``; ``ignore_if_connected=True``
            returns early without relaunching, though the file is still
            repointed for subsequent ops. Invalid input (a missing path that
            isn't valid base64, an empty string) is ignored and the net's
            previously materialised script stays in effect.

            ``halt`` (OpenOCD only) runs ``reset halt`` once the daemon is
            up. Note what that is: a **reset** followed by a halt -- OpenOCD
            pulses nRESET, so anything the core was holding is gone. On a
            part that executes in place out of QSPI this re-runs the
            bootloader. When you want the core stopped *where it is* with
            XIP untouched -- the usual want straight after ``flash()`` --
            call :meth:`halt` instead. On J-Link, whose connect ladder has no
            equivalent, ``halt=True`` raises ``ValueError`` before the probe
            is touched; attach a halt-first ``.JLinkScript`` via
            ``connect(script=...)`` there.
            """
            if halt and self.backend != BACKEND_OPENOCD:
                raise ValueError(
                    f"connect(halt=True) is OpenOCD-only, and debug net "
                    f"'{self.name}' uses the {self.backend} backend, which has "
                    f"no halt-on-connect. Attach a halt-first .JLinkScript via "
                    f"connect(script=...) instead."
                )
            speed = speed or self.speed
            transport = transport or self.transport

            cfg_path = self._route_connect_overrides(
                script, openocd_config, jlink_script)

            if self.backend == BACKEND_OPENOCD:
                existing = get_openocd_status(serial=self.serial)
                if existing['running']:
                    if ignore_if_connected:
                        return {
                            'already_running': 'ok',
                            'pid': existing.get('pid'),
                            'serial': self.serial,
                            'gdb_port': self.gdb_port,
                            'tcl_port': self.openocd_tcl_port,
                            'telnet_port': self.openocd_telnet_port,
                            'rtt_telnet_port': self.rtt_telnet_port,
                            'backend': BACKEND_OPENOCD,
                        }
                    if not force:
                        raise RuntimeError(
                            f"OpenOCD is already running for debug net "
                            f"'{self.name}' (pid {existing.get('pid')}). "
                            f"Pass force=True to restart or "
                            f"ignore_if_connected=True to reuse."
                        )
                    # force=True: start_openocd_gdbserver internally calls
                    # stop_openocd before launching, so we don't need to
                    # stop here explicitly.

                # Speed ladder. Each attempt fully tears down and re-launches
                # OpenOCD, so this is an expensive loop (~8s per failed
                # attempt). The ladder is short on purpose.
                last_exc = None
                for attempt_speed in openocd_speed_ladder(speed):
                    try:
                        return start_openocd_gdbserver(
                            device=self.device,
                            address=self._net_info.get('address'),
                            speed=attempt_speed,
                            transport=transport,
                            halt=halt,
                            gdb_port=self.gdb_port,
                            telnet_port=self.openocd_telnet_port,
                            tcl_port=self.openocd_tcl_port,
                            rtt_telnet_port=self.rtt_telnet_port,
                            serial=self.serial,
                            openocd_config=cfg_path,
                            probe_channel=self.probe_channel,
                        )
                    except Exception as exc:  # noqa: BLE001 — surface last error
                        last_exc = exc
                        continue
                raise last_exc if last_exc is not None else RuntimeError(
                    f"OpenOCD failed to connect to debug net '{self.name}'"
                )

            return connect_jlink(
                speed=speed,
                device=self.device,
                transport=transport,
                serial=self.serial,
                gdb_port=self.gdb_port,
                rtt_telnet_port=self.rtt_telnet_port,
                script_file=self._jlink_script_path,
                force=force,
                ignore_if_connected=ignore_if_connected,
            )

        def disconnect(self):
            """Stop the gdbserver for this probe, and drop this net's overrides.

            A per-connect script or cfg belongs to the session, not to the
            box. Without the clear it outlives the session that established
            it, so the next operation on this net silently runs under it --
            the same leak the HTTP ``/debug/disconnect`` path fixes.

            Only the **per-net** files are cleared. The box-wide cfg written
            from the net record (see :func:`materialise_user_script`) is
            shared with the HTTP debug service and is not ours to remove.

            Returns the same status dict on both backends (``{'stop': 'ok'}``
            on a clean stop), so a script need not branch on the probe type.
            """
            if self.backend == BACKEND_OPENOCD:
                try:
                    stop_openocd(
                        serial=self.serial, tcl_port=self.openocd_tcl_port)
                    return {'stop': 'ok'}
                finally:
                    from lager.debug.api import clear_config_file
                    clear_config_file(self.name)
                    self._openocd_config_override = None
            try:
                result = disconnect(serial=self.serial, gdb_port=self.gdb_port)
            finally:
                from lager.debug.api import clear_script_file
                clear_script_file(self.name)
                self._jlink_script_path = None
            return result

        @_policy_gated('reset')
        def reset(self, halt=False):
            """Reset the device — same return shape (newline-joined output) for both backends.

            Wrapped in :meth:`_self_heal` so a reset fired in the settling
            window right after ``flash()`` (or against a momentarily-dropped
            link/daemon) recovers instead of throwing. The retry never disturbs
            a running server (so a live RTT reader is safe) and never
            auto-restarts a DA1469x — see :meth:`_self_heal`.
            """
            def _reset():
                if self.backend == BACKEND_OPENOCD:
                    self._ensure_openocd_running()
                    return self._openocd_rpc().reset(halt=halt) or ''
                return '\n'.join(
                    reset_device(halt=halt, serial=self.serial, gdb_port=self.gdb_port,
                                  script_file=self._jlink_script_path)
                )
            return self._self_heal(_reset)

        @_policy_gated('halt')
        def halt(self):
            """Halt the target where it is. OpenOCD only.

            Not the same thing as ``reset(halt=True)``. That one runs
            OpenOCD's ``reset halt``, which pulses nRESET and re-enters
            through the reset vector; this issues a bare ``halt``, so the
            core stops at whatever it was executing and nRESET is never
            touched.

            The distinction is load-bearing on parts that execute in place
            out of QSPI. :meth:`_self_heal` already documents the DA1469x
            case from the other side: its ``flash()`` deliberately leaves
            the server down because an unhalted (re)attach "risks silent
            QSPI-XIP garbage reads". Halting in place is how you attach
            after a program without disturbing the image you just wrote.

            Wrapped in :meth:`_self_heal` for the same reason :meth:`reset`
            is -- fired in the settling window right after ``flash()`` it
            should recover rather than throw. Returns the RPC output as a
            string.

            J-Link has no standalone halt-in-place primitive: both
            ``reset_device`` and ``gdb_reset`` reset first. On that backend
            the halt-first ``.JLinkScript`` handed to ``connect(script=...)``
            is what does this job.
            """
            if self.backend != BACKEND_OPENOCD:
                raise NotImplementedError(
                    f"halt() is OpenOCD-only, and debug net '{self.name}' "
                    f"uses the J-Link backend, which has no halt-in-place "
                    f"primitive (reset_device/gdb_reset both reset first). "
                    f"Attach a halt-first .JLinkScript via "
                    f"connect(script=...) instead."
                )

            def _halt():
                self._ensure_openocd_running()
                return self._openocd_rpc().halt() or ''
            return self._self_heal(_halt)

        @_policy_gated('flash')
        def flash(self, firmware_path, flash_address=None, *, version=None):
            """Flash firmware to device. Returns combined output as a string.

            ``.hex`` and ``.elf`` files carry their own load addresses in the
            file format and the ``flash_address`` argument is ignored for
            them. ``.bin`` files have no embedded address, so callers MUST
            pass ``flash_address`` — silently defaulting to ``0x0`` writes
            to the wrong location on every Cortex-M part whose flash base
            isn't aliased to 0 (STM32: ``0x08000000``, nRF52/53:
            ``0x00000000`` *is* flash but only by coincidence). Pass the
            target's flash base explicitly to avoid foot-guns.

            Raises ``RuntimeError`` when the probe reports the flash failed:
            nothing programmed, or a failed read-back compare, on J-Link as
            on OpenOCD. The message carries the failing line and the output.

            A successful flash is recorded as this net's current image
            (``lager debug NET status``, and ``dutState.firmware`` in the run
            record): the file's SHA-256, name, format and size, the time,
            ``version`` if given, and whether the read-back compare passed.
            The same facts are on :attr:`last_flash` afterwards. Recording
            never fails the flash.
            """
            import os
            ext = os.path.splitext(firmware_path)[1].lower()
            if ext not in ('.hex', '.bin', '.elf'):
                raise ValueError(f"Unsupported firmware file type: {ext}")
            if ext == '.bin' and flash_address is None:
                raise ValueError(
                    f"Flashing a .bin file requires an explicit "
                    f"flash_address (e.g. 0x08000000 for STM32). "
                    f"Pass flash_address=... to flash()."
                )
            if self.backend == BACKEND_OPENOCD:
                self._ensure_openocd_running()
                # OpenOCD's ``program`` reads the load address from the file
                # for .hex/.elf and uses the trailing address for .bin. How
                # the target is programmed -- ``program`` itself, or the
                # RAM-resident flash_loader for a DA1469x, which has no
                # OpenOCD QSPI driver -- is ``openocd_flash``'s decision,
                # shared with the HTTP service so ``lager debug <net>
                # flash`` and this method cannot take different paths for
                # one target. A DA1469x takes the absolute XIP address
                # (0x16000000), exactly as on the J-Link path.
                address = flash_address if ext == '.bin' else None
                output = '\n'.join(flash_target(
                    self._openocd_rpc(timeout=FLASH_RPC_TIMEOUT_S),
                    self.device, firmware_path, address=address,
                ))
                self._record_flash(firmware_path, ext, flash_address, output, version)
                return output
            if ext == '.hex':
                files = ([firmware_path], [], [])
            elif ext == '.bin':
                files = ([], [(firmware_path, flash_address)], [])
            else:  # .elf
                files = ([], [], [firmware_path])

            output, failure = _drain(flash_device(
                files, mcu=self.device, serial=self.serial,
                gdb_port=self.gdb_port, rtt_telnet_port=self.rtt_telnet_port,
                script_file=self._jlink_script_path,
            ))
            if failure:
                raise _classified(DebugBackendError(
                    f"flash on debug net '{self.name}' failed: {failure}\n{output}"))
            self._record_flash(firmware_path, ext, flash_address, output, version)
            return output

        #: What the last successful :meth:`flash` on this object wrote: the
        #: record entry (sha256, fileName, format, bytes, verified, ...), or
        #: None before any flash.
        last_flash = None

        def _record_flash(self, firmware_path, ext, flash_address, output, version):
            try:
                from ..debug import failure as _failure
                from ..util import dut_images as _image_record
                verified, _note = _failure.verify_outcome(str(output or '').splitlines())
                sha, size = _image_record.sha256_file(firmware_path)
                fmt = ext.lstrip('.')
                entry = _image_record.record_flash(
                    self.name, sha256=sha, size=size, file_name=firmware_path,
                    fmt=fmt, address=flash_address if fmt == 'bin' else None,
                    version=version, verified=verified,
                    source=_image_record.SOURCE_SCRIPT,
                )
                self.last_flash = entry or {
                    'net': self.name, 'sha256': sha, 'bytes': size, 'format': fmt,
                    'verified': verified, 'version': version,
                }
            except Exception:  # pylint: disable=broad-except
                logger.warning("could not record the image flashed on debug net %s",
                               self.name, exc_info=True)

        def _record_erase(self, start, length):
            try:
                from ..util import dut_images as _image_record
                if self.backend == BACKEND_OPENOCD:
                    from ..debug.openocd_flash import resolve_erase_range
                    full = resolve_erase_range(self.device, start, length) is None
                else:
                    from ..debug.api import jlink_erase_plan
                    full = jlink_erase_plan(self.device, self._jlink_script_path,
                                            start=start, length=length) is None
                _image_record.record_erase(self.name, full=full,
                                           source=_image_record.SOURCE_SCRIPT)
            except Exception:  # pylint: disable=broad-except
                logger.warning("could not record the erase on debug net %s",
                               self.name, exc_info=True)

        @_policy_gated('erase')
        def erase(self, start=None, length=None):
            """Erase flash. Returns combined output as a string.

            With no arguments: the whole chip on most targets, and on a
            DA1469x the first 1 MiB of the external QSPI from ``0x16000000``
            (or the ``LAGER_ERASE_RANGE`` line of the net's JLinkScript, on
            J-Link). With ``start`` and ``length``, always given together:
            exactly that range, on either backend and any target. Pass
            absolute addresses; on a DA1469x that is the XIP address
            (``0x16000000`` for the start of QSPI), as ``flash()`` takes it,
            and the range must lie inside the QSPI XIP window. A range the
            target cannot erase raises ``ValueError`` before the probe is
            touched. When a range applies, the first output line names it.

            Raises ``RuntimeError`` when J-Link erased nothing (it never
            attached, or never confirmed the erase), as the OpenOCD path
            raises for a failed erase.
            """
            if (start is None) != (length is None):
                raise ValueError('erase() takes both start and length, or neither')
            def _erase():
                if self.backend == BACKEND_OPENOCD:
                    self._ensure_openocd_running()
                    # Same shared dispatch as the HTTP service: every flash
                    # bank on a generic target, the flash_loader's QSPI
                    # range erase on a DA1469x.
                    return '\n'.join(erase_target(
                        self._openocd_rpc(timeout=ERASE_RPC_TIMEOUT_S), self.device,
                        start=start, length=length,
                    ))
                output, failure = _drain(chip_erase(
                    device=self.device, speed=self.speed, transport=self.transport,
                    serial=self.serial, script_file=self._jlink_script_path,
                    start=start, length=length,
                ))
                if failure:
                    # Not a DebugError: _self_heal retries a DebugError, and
                    # J-Link already answered this erase. DebugBackendError
                    # is still a RuntimeError, as this was before.
                    raise _classified(DebugBackendError(
                        f"erase on debug net '{self.name}' failed: {failure}\n{output}"))
                return output
            output = self._self_heal(_erase)
            self._record_erase(start, length)
            return output

        def read_memory(self, address, length):
            """Read memory from target device."""
            def _read():
                if self.backend == BACKEND_OPENOCD:
                    self._ensure_openocd_running()
                    return self._openocd_rpc(timeout=30).read_memory(address, length)
                return debug_read_memory(
                    address, length, mcu=self.device,
                    serial=self.serial, gdb_port=self.gdb_port,
                    script_file=self._jlink_script_path,
                )
            return self._self_heal(_read)

        def status(self):
            """Get connection status as a backend-agnostic dict.

            Always contains:

            * ``running`` (bool): is a gdbserver up for this probe?
            * ``pid`` (int or None): the gdbserver PID, when running.
            * ``backend`` (str): ``'jlink'`` or ``'openocd'``.

            Backend-specific extras (e.g. J-Link's ``cmdline``) pass
            through unchanged, but consumers writing portable code should
            stick to the three guaranteed keys.
            """
            if self.backend == BACKEND_OPENOCD:
                raw = get_openocd_status(serial=self.serial)
            else:
                jlink_st = get_jlink_status(serial=self.serial, gdb_port=self.gdb_port)
                gdbserver_st = get_jlink_gdbserver_status(serial=self.serial)
                # Either PID file path may carry truth (CLI uses gdbserver,
                # Python API uses legacy /tmp/jlink.pid). Prefer the running
                # one; if both report running, J-Link status wins (it's the
                # more authoritative cmdline source).
                if gdbserver_st['running'] and not jlink_st['running']:
                    raw = gdbserver_st
                else:
                    raw = jlink_st

            normalised = {
                'running': bool(raw.get('running', False)),
                'pid': raw.get('pid'),
                'backend': self.backend,
            }
            # Pass through backend-specific extras (cmdline, etc.) without
            # letting them clobber the guaranteed keys above.
            for k, v in raw.items():
                if k not in normalised:
                    normalised[k] = v
            return normalised

        def rtt(self, channel=0, search_addr=None, search_size=None, chunk_size=None):
            """Open an RTT (Real-Time Transfer) session.

            Returns a context manager exposing ``read_some(timeout=...)``,
            ``write(data)`` and ``read_until(pattern, timeout=...)``. The
            OpenOCD and J-Link implementations behave identically from the
            caller's perspective. A console capture of this channel
            (``lager console NET:rtt0``) pauses while the session is open.
            """
            from lager.console.rtt_source import rtt_console_name
            return RttSession(
                self.open_rtt_session(channel=channel, search_addr=search_addr,
                                      search_size=search_size, chunk_size=chunk_size),
                rtt_console_name(self.name, channel))

        def open_rtt_session(self, channel=0, search_addr=None, search_size=None,
                             chunk_size=None):
            """The backend's own RTT session, without the console-capture pause.

            For the console capture itself; scripts use :meth:`rtt`.
            """
            if self.backend == BACKEND_OPENOCD:
                return _OpenOcdRtt(
                    channel=channel,
                    rtt_telnet_port=self.rtt_telnet_port,
                    tcl_port=self.openocd_tcl_port,
                    search_addr=search_addr,
                    search_size=search_size,
                )
            return RTT(
                device=self.device, channel=channel,
                search_addr=search_addr, search_size=search_size, chunk_size=chunk_size,
                serial=self.serial, rtt_telnet_port=self.rtt_telnet_port,
                gdb_port=self.gdb_port,
            )

        def console(self, channel=0):
            """The console capture of RTT *channel*: history, ``expect``, many readers.

            The same object ``UARTNet.console`` returns, for the capture named
            ``NET:rtt<channel>``. It reads only while a GDB server runs for this
            net, and pauses while :meth:`rtt` or ``gdbserver --rtt`` holds the
            channel. For text logs; defmt output needs :meth:`rtt_defmt`.

            Example:
                dbg.connect()
                con = dbg.console()
                dbg.reset()
                con.expect(r'Booted', timeout=10)
            """
            from lager.console.rtt_source import rtt_console_name
            from lager.protocols.uart.console_client import Console
            return Console(rtt_console_name(self.name, channel))

        def rtt_defmt(self, elf, channel=0, search_addr=None, search_size=None,
                      chunk_size=None, *, defmt_print_bin=None, read_timeout=0.5):
            """Open an RTT session and decode defmt frames via ``defmt-print``.

            Same as :meth:`rtt`, but instead of raw bytes you get **decoded**
            log lines through ``read_line(timeout=...)`` / iteration. Use this
            for firmware that logs with the ``defmt`` framework (very common in
            embedded Rust) — raw RTT bytes from such firmware are a compressed
            binary format and are not human-readable on their own.

            Args:
                elf: Path to the firmware ELF currently flashed on the DUT.
                    Must match exactly — defmt needs its symbol metadata to
                    decode. Relative paths resolve against the script's working
                    directory on the box (your synced project).
                channel: RTT channel number (default 0).
                search_addr / search_size / chunk_size: forwarded to
                    :meth:`rtt` for RTT control-block discovery.
                defmt_print_bin: Override the ``defmt-print`` binary (path or
                    name on PATH). Defaults to the box's installed copy.
                read_timeout: Poll interval (seconds) for the internal RTT
                    read loop.

            Returns:
                A context manager exposing ``read_line(timeout=None) -> str |
                None`` and iteration over decoded lines. ``defmt-print`` is
                spawned on enter and torn down on exit.

            Example::

                dbg.connect()
                with dbg.rtt_defmt(elf="build/app.elf") as logs:
                    import time
                    deadline = time.time() + 10
                    while time.time() < deadline:
                        line = logs.read_line(timeout=1.0)
                        if line:
                            print(line)
            """
            raw = self.rtt(
                channel=channel, search_addr=search_addr,
                search_size=search_size, chunk_size=chunk_size,
            )
            return _DefmtRtt(
                raw, elf,
                defmt_print_bin=defmt_print_bin,
                read_timeout=read_timeout,
            )

        @contextlib.contextmanager
        def session(self, *, speed=None, transport=None, connect=True,
                    ignore_if_connected=True, disconnect_on_exit=True):
            """Scoped debug session: owns the probe for the ``with`` block.

            Encodes the safe ordering so each script doesn't rediscover it. The
            yielded object is the net itself, so the full surface
            (``flash`` / ``rtt`` / ``rtt_defmt`` / ``reset`` / ``read_memory`` …)
            is available::

                with dbg.session() as s:
                    s.flash("app.hex")              # built-in stop->flash->restart
                    with s.rtt_defmt(elf="app.elf") as logs:
                        s.reset(halt=False)         # reader re-attaches after the blip
                        for line in logs:
                            ...

            The reader survives the flash/reset probe-grab because
            :class:`lager.debug.RTT` is reconnect-aware (Issue 1) — ``session``
            just guarantees connect-up-front and teardown-on-exit.

            Args:
                speed / transport: forwarded to :meth:`connect`.
                connect: connect on entry (default True). Set False to attach to
                    an already-running server you manage yourself.
                ignore_if_connected: when connecting, reuse an existing server
                    instead of raising if one is already up (default True). This
                    reuses the regression-safe ``connect`` path that never
                    restarts a live server.
                disconnect_on_exit: stop the gdbserver on exit (default True) for
                    guaranteed teardown. Set False to leave the server running for
                    later commands.
            """
            if connect:
                self.connect(
                    speed=speed, transport=transport,
                    ignore_if_connected=ignore_if_connected,
                )
            try:
                yield self
            finally:
                if disconnect_on_exit:
                    try:
                        self.disconnect()
                    except Exception:  # noqa: BLE001 — teardown must not mask errors
                        pass

    def make_debug(name, net_info=None):  # type: ignore
        """Factory function to create a DebugNet instance."""
        return DebugNet(name, net_info or {})

    _debug_available = True

except Exception:  # fallback no-op if debug module not available
    def make_debug(name, net_info=None):  # type: ignore
        """Factory function to create a fallback _NullDebug instance."""
        return _NullDebug(name, net_info)

    _debug_available = False


# A Box whose container cannot reach the probe (macOS) starts with
# LAGER_HOSTLINK=1 and gets a debug net that calls the host instead. Unset,
# which is every Linux Box, nothing below runs and nothing changes.
import os as _os  # noqa: E402
if _os.environ.get('LAGER_HOSTLINK') == '1':
    from ..hostlink.debug_proxy import make_debug  # type: ignore  # noqa: E402,F811

# Re-export DebugNet for type hints (use _NullDebug as fallback type)
if not _debug_available:
    DebugNet = _NullDebug  # type: ignore


__all__ = [
    'DebugNet', '_NullDebug', 'make_debug', '_debug_available',
    'materialise_user_script', 'allocate_probe_slot',
    'openocd_speed_ladder', '_DefmtRtt', '_resolve_defmt_print',
    'RttSession', 'RttTimeout',
]
