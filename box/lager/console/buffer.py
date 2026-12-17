# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
A bounded, multi-reader line buffer for a DUT console.

The capture thread feeds raw bytes in with :meth:`ConsoleBuffer.feed`; any
number of readers pull lines out with :meth:`ConsoleBuffer.read`, each with
its own cursor. Nothing a reader does changes what another reader sees.

Cursors
-------
Every complete line gets a sequence number, ``seq``, counted from 0 and never
reused. A reader asks for the lines with ``seq >= since`` and gets back
``next_cursor``, the ``since`` to pass next time. When the buffer has dropped
lines the reader had not read yet (it holds at most ``max_bytes`` of text),
the reply says ``truncated: True``.

Partial lines
-------------
Text with no newline yet (a shell prompt, a progress bar) is held back until
the newline arrives, or until no byte has come for ``partial_flush_s``; then
it becomes a line of its own, marked ``partial``. So a prompt such as
``login: `` is readable, and matchable, a fraction of a second after it is
printed.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional, Pattern

#: Default size of the text a buffer keeps (1 MiB), per captured stream.
DEFAULT_MAX_BYTES = 1024 * 1024
#: Seconds without a byte before a partial line is released.
DEFAULT_PARTIAL_FLUSH_S = 0.2
#: Longest single line kept; longer runs without a newline are split.
MAX_LINE_BYTES = 16 * 1024


@dataclass(frozen=True)
class Line:
    seq: int
    #: Wall-clock time (Unix seconds) the line's first byte arrived.
    t: float
    #: Monotonic time of the same moment, for "the last N seconds".
    mono: float
    text: str
    partial: bool = False

    def to_dict(self) -> dict:
        out = {'seq': self.seq, 't': round(self.t, 6), 'text': self.text}
        if self.partial:
            out['partial'] = True
        return out


@dataclass
class ReadResult:
    lines: list
    next_cursor: int
    truncated: bool
    #: 'matched', 'max_lines', 'timeout' or 'closed'.
    reason: str
    #: The line that matched ``until``, if any.
    match: Optional[Line] = None

    def to_dict(self) -> dict:
        out = {
            'lines': [line.to_dict() for line in self.lines],
            'next_cursor': self.next_cursor,
            'truncated': self.truncated,
            'reason': self.reason,
        }
        if self.match is not None:
            out['match'] = self.match.to_dict()
        return out


def _decode(raw: bytes) -> str:
    return raw.decode('utf-8', errors='replace').rstrip('\r')


class ConsoleBuffer:
    """Thread-safe ring of console lines with per-reader cursors."""

    def __init__(self, max_bytes: int = DEFAULT_MAX_BYTES,
                 partial_flush_s: float = DEFAULT_PARTIAL_FLUSH_S,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic):
        if max_bytes <= 0:
            raise ValueError('max_bytes must be positive')
        self.max_bytes = max_bytes
        self.partial_flush_s = partial_flush_s
        self._clock = clock
        self._mono = monotonic
        self._cond = threading.Condition()
        self._lines: deque = deque()
        self._bytes = 0
        self._next_seq = 0
        self._pending = bytearray()
        self._pending_t: Optional[tuple] = None
        self._pending_last_mono = 0.0
        self._closed = False
        self._last_cr = False
        self.total_bytes_in = 0

    # ------------------------------------------------------------------
    # Writer side
    # ------------------------------------------------------------------

    def feed(self, data: bytes) -> None:
        """Add raw bytes from the device."""
        if not data:
            return
        with self._cond:
            now = (self._clock(), self._mono())
            self.total_bytes_in += len(data)
            added = False
            for byte_line in data.splitlines(keepends=True):
                if self._last_cr and not self._pending and byte_line.startswith(b'\n'):
                    # The \n of a \r\n split across two reads: the \r
                    # already ended the line.
                    byte_line = byte_line[1:]
                    self._last_cr = False
                    if not byte_line:
                        continue
                self._last_cr = byte_line.endswith(b'\r')
                if self._pending_t is None:
                    self._pending_t = now
                self._pending.extend(byte_line)
                if byte_line.endswith((b'\n', b'\r')):
                    self._commit(partial=False)
                    added = True
                elif len(self._pending) >= MAX_LINE_BYTES:
                    self._commit(partial=True)
                    added = True
            self._pending_last_mono = now[1]
            if added:
                self._cond.notify_all()

    def flush_partial(self, force: bool = False) -> bool:
        """Release a held partial line once it has been idle long enough.

        The capture loop calls this between reads. Returns True when a line
        was released.
        """
        with self._cond:
            if not self._pending:
                return False
            idle = self._mono() - self._pending_last_mono
            if not force and idle < self.partial_flush_s:
                return False
            self._commit(partial=True)
            self._cond.notify_all()
            return True

    def mark(self, text: str) -> None:
        """Insert a lager note (``[lager] paused ...``) as its own line."""
        with self._cond:
            if self._pending:
                self._commit(partial=True)
            now = (self._clock(), self._mono())
            self._append(Line(self._next_seq, now[0], now[1], f'[lager] {text}'))
            self._cond.notify_all()

    def close(self) -> None:
        """Wake every waiting reader; later reads return at once."""
        with self._cond:
            if self._pending:
                self._commit(partial=True)
            self._closed = True
            self._cond.notify_all()

    def _commit(self, *, partial: bool) -> None:
        raw = bytes(self._pending)
        t_wall, t_mono = self._pending_t or (self._clock(), self._mono())
        self._pending.clear()
        self._pending_t = None
        text = _decode(raw.rstrip(b'\n')) if not partial else _decode(raw)
        self._append(Line(self._next_seq, t_wall, t_mono, text, partial))

    def _append(self, line: Line) -> None:
        self._lines.append(line)
        self._next_seq += 1
        self._bytes += len(line.text) + 1
        while self._bytes > self.max_bytes and len(self._lines) > 1:
            old = self._lines.popleft()
            self._bytes -= len(old.text) + 1

    # ------------------------------------------------------------------
    # Reader side
    # ------------------------------------------------------------------

    @property
    def first_seq(self) -> int:
        with self._cond:
            return self._lines[0].seq if self._lines else self._next_seq

    @property
    def next_seq(self) -> int:
        with self._cond:
            return self._next_seq

    def stats(self) -> dict:
        with self._cond:
            return {
                'lines': len(self._lines),
                'bytes': self._bytes,
                'max_bytes': self.max_bytes,
                'first_cursor': self._lines[0].seq if self._lines else self._next_seq,
                'next_cursor': self._next_seq,
                'bytes_in': self.total_bytes_in,
            }

    def cursor_for_age(self, seconds: float) -> int:
        """The cursor of the first line no older than *seconds*."""
        with self._cond:
            cutoff = self._mono() - max(0.0, seconds)
            for line in self._lines:
                if line.mono >= cutoff:
                    return line.seq
            return self._next_seq

    def read(self, since: Optional[int] = None, *,
             until: Optional[Pattern] = None,
             timeout: float = 0.0,
             max_lines: Optional[int] = None,
             return_on_data: bool = False) -> ReadResult:
        """Lines with ``seq >= since``.

        Args:
            since: First cursor wanted. ``None`` means the oldest line held.
            until: Stop after the first line this pattern matches (searched
                with ``re.search``). The matching line is the last one
                returned.
            timeout: Seconds to wait for more lines (or for the match). 0
                returns what is there now.
            max_lines: Stop after this many lines.
            return_on_data: Return as soon as at least one line is there,
                instead of waiting out *timeout* (a follow loop).

        The reply's ``reason`` says why it ended: ``matched``, ``max_lines``,
        ``timeout`` (also used for an immediate read with nothing to wait
        for) or ``closed``.
        """
        if isinstance(until, str):
            until = re.compile(until)
        deadline = self._mono() + max(0.0, timeout)
        out: list = []
        truncated = False
        with self._cond:
            first = self._lines[0].seq if self._lines else self._next_seq
            cursor = first if since is None else max(0, int(since))
            if cursor < first:
                truncated = True
                cursor = first
            if cursor > self._next_seq:
                cursor = self._next_seq
            while True:
                first = self._lines[0].seq if self._lines else self._next_seq
                if cursor < first:
                    # Evicted while we waited.
                    truncated = True
                    cursor = first
                start = cursor - first
                for i in range(start, len(self._lines)):
                    line = self._lines[i]
                    out.append(line)
                    cursor = line.seq + 1
                    if until is not None and until.search(line.text):
                        return ReadResult(out, cursor, truncated, 'matched', line)
                    if max_lines is not None and len(out) >= max_lines:
                        return ReadResult(out, cursor, truncated, 'max_lines')
                if self._closed:
                    return ReadResult(out, cursor, truncated, 'closed')
                if return_on_data and out:
                    return ReadResult(out, cursor, truncated, 'timeout')
                remaining = deadline - self._mono()
                if remaining <= 0:
                    return ReadResult(out, cursor, truncated, 'timeout')
                self._cond.wait(min(remaining, 0.5))
