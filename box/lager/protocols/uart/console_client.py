# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
The console of a UART net, read from a script on the box.

    from lager import Net, NetType

    uart = Net.get('DUT_UART', NetType.UART)
    con = uart.console            # starts the box's capture of this net

    con.write('reboot', newline=True)
    m = con.expect(r'Booted in (\\d+) ms', timeout=20)
    print(m.group(1))

    for line in con.lines(since=-5):    # the last five seconds
        print(line.t, line.text)

The capture runs in the box HTTP server, so any number of scripts and CLI
users can read the same console at once without taking the port from each
other. Writes go through one holder at a time (the write lease).
"""

from __future__ import annotations

import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import List, Optional, Pattern, Union

#: Where the box HTTP server listens, seen from a script on the box.
DEFAULT_URL = 'http://127.0.0.1:{port}'.format(port=os.environ.get('LAGER_HTTP_PORT', '9000'))
#: The longest single long poll the server allows.
_MAX_POLL_S = 60.0


class ConsoleError(Exception):
    """The box refused or could not serve a console request."""

    def __init__(self, message, *, status=None, code=None, body=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body or {}


class ConsoleTimeout(ConsoleError, TimeoutError):
    """``expect`` saw no match in time. ``lines`` holds what did arrive."""

    def __init__(self, message, lines):
        super().__init__(message, code='timeout')
        self.lines = lines


class ConsoleWriteInUse(ConsoleError):
    """Another client holds this console's write lease."""

    @property
    def held_by(self):
        return self.body.get('held_by')


@dataclass(frozen=True)
class Line:
    seq: int
    t: float
    text: str
    partial: bool = False

    @classmethod
    def from_dict(cls, d):
        return cls(int(d['seq']), float(d['t']), str(d['text']), bool(d.get('partial')))

    def __str__(self):
        return self.text


class ConsoleMatch:
    """A successful :meth:`Console.expect`: the regex match and the line."""

    def __init__(self, match, line: Line, lines: List[Line]):
        self.match = match
        self.line = line
        #: Every line read while waiting, the matching line last.
        self.lines = lines

    def group(self, *args):
        return self.match.group(*args)

    def groups(self):
        return self.match.groups()

    def groupdict(self):
        return self.match.groupdict()

    def __repr__(self):
        return f'<ConsoleMatch seq={self.line.seq} text={self.line.text!r}>'


Since = Union[None, int, float, str]


def _since_param(since: Since) -> Optional[str]:
    """``lines(since=...)``: a cursor (int >= 0), seconds ago (negative
    number), ``'now'``, ``'-30s'``-style text, or None (everything held)."""
    if since is None:
        return None
    if isinstance(since, bool):
        raise TypeError('since: expected a cursor, a negative number of seconds, or a string')
    if isinstance(since, int) and since >= 0:
        return str(since)
    if isinstance(since, (int, float)):
        if since > 0:
            raise ValueError('since: a float is an age in seconds and must be negative, e.g. -5.0')
        return f'-{abs(float(since))}s'
    return str(since)


def _with_inline_flags(regex) -> str:
    """The pattern text with its IGNORECASE/MULTILINE/DOTALL flags inline,
    so the box matches the same lines as the compiled pattern does here."""
    flags = ''
    if regex.flags & re.IGNORECASE:
        flags += 'i'
    if regex.flags & re.MULTILINE:
        flags += 'm'
    if regex.flags & re.DOTALL:
        flags += 's'
    text = regex.pattern if isinstance(regex.pattern, str) else regex.pattern.decode()
    return f'(?{flags}){text}' if flags else text


class Console:
    """A UART net's console capture on this box.

    The object keeps its own cursor, starting at "now" when it is created:
    :meth:`expect` and :meth:`read_new` see only lines that arrive after
    that, and each advances the cursor past what it returned. :meth:`lines`
    takes an explicit ``since`` and leaves the cursor alone.
    """

    def __init__(self, net: str, *, base_url: str = DEFAULT_URL,
                 holder: Optional[str] = None):
        self.net = net
        self.base_url = base_url.rstrip('/')
        self.holder = holder or f'script:{socket.gethostname()}:{os.getpid()}'
        # Starting the capture here, not on first use, is what makes "now"
        # mean now: lines printed between this call and the first expect()
        # are not missed.
        self._cursor: Optional[int] = self._now_cursor()

    # -- HTTP -----------------------------------------------------------

    def _url(self, suffix=''):
        return f'{self.base_url}/console/{urllib.parse.quote(self.net, safe="")}{suffix}'

    def _request(self, method, url, body=None, timeout=10.0):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode() or '{}')
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode() or '{}')
            except ValueError:
                payload = {}
            message = payload.get('error') or f'HTTP {e.code}'
            cls = ConsoleWriteInUse if payload.get('code') == 'write_in_use' else ConsoleError
            raise cls(message, status=e.code, code=payload.get('code'), body=payload) from None
        except urllib.error.URLError as e:
            raise ConsoleError(f'the box console service at {self.base_url} did not answer: '
                               f'{e.reason}') from None

    def _get(self, *, since=None, until=None, wait=0.0, max_lines=None, follow=False):
        q = {'wait': f'{wait:.3f}'}
        if since is not None:
            q['since'] = since
        if until is not None:
            q['until'] = until
        if max_lines is not None:
            q['max_lines'] = str(max_lines)
        if follow:
            q['follow'] = '1'
        url = self._url('?' + urllib.parse.urlencode(q))
        return self._request('GET', url, timeout=wait + 10.0)

    def _now_cursor(self) -> int:
        return int(self._get(since='now', wait=0, max_lines=1)['next_cursor'])

    # -- reading --------------------------------------------------------

    @property
    def cursor(self) -> int:
        """Where :meth:`expect` and :meth:`read_new` continue from."""
        if self._cursor is None:
            self._cursor = self._now_cursor()
        return self._cursor

    def mark(self) -> int:
        """Move the cursor to "now" and return it (skip everything so far)."""
        self._cursor = self._now_cursor()
        return self._cursor

    def status(self) -> dict:
        """The capture's state (``running``, ``paused``, ...) and buffer stats."""
        body = self._get(since='now', wait=0, max_lines=1)
        return {k: body.get(k) for k in ('net', 'state', 'first_cursor', 'next_cursor',
                                         'last_error') if k in body}

    def lines(self, since: Since = None, *, timeout: float = 0.0,
              max_lines: Optional[int] = None) -> List[Line]:
        """The buffered lines from *since* on.

        Args:
            since: A cursor (``int``), seconds ago (``-30`` or ``-30.0``),
                ``'-2m'``-style text, ``'now'``, or None for everything the
                box still holds.
            timeout: Wait up to this long for lines to arrive (0 returns at
                once).
            max_lines: At most this many lines.
        """
        body = self._get(since=_since_param(since), wait=min(timeout, _MAX_POLL_S),
                         max_lines=max_lines)
        return [Line.from_dict(d) for d in body.get('lines', [])]

    def read_new(self, timeout: float = 0.0) -> List[Line]:
        """Lines after the cursor (waiting up to *timeout* for the first one)."""
        body = self._get(since=str(self.cursor), wait=min(timeout, _MAX_POLL_S),
                         follow=True)
        self._cursor = int(body['next_cursor'])
        return [Line.from_dict(d) for d in body.get('lines', [])]

    def expect(self, pattern: Union[str, Pattern], timeout: float = 10.0,
               since: Since = None) -> ConsoleMatch:
        """Wait for a line matching *pattern* (``re.search``).

        Searches from *since* if given, else from the cursor, and leaves the
        cursor just after the matching line, so a second ``expect`` looks only
        at what follows. Raises :class:`ConsoleTimeout` (a ``TimeoutError``)
        if nothing matches within *timeout* seconds.
        """
        import time
        regex = re.compile(pattern) if isinstance(pattern, str) else pattern
        box_pattern = _with_inline_flags(regex)
        start = _since_param(since) if since is not None else str(self.cursor)
        deadline = time.monotonic() + max(0.0, timeout)
        seen: List[Line] = []
        while True:
            wait = max(0.0, min(deadline - time.monotonic(), _MAX_POLL_S))
            body = self._get(since=start, until=box_pattern, wait=wait)
            got = [Line.from_dict(d) for d in body.get('lines', [])]
            seen.extend(got)
            self._cursor = int(body['next_cursor'])
            start = str(self._cursor)
            if body.get('reason') == 'matched' and got:
                line = got[-1]
                m = regex.search(line.text)
                if m is not None:
                    return ConsoleMatch(m, line, seen)
            if time.monotonic() >= deadline:
                tail = '; last line: ' + repr(seen[-1].text) if seen else ''
                raise ConsoleTimeout(
                    f'no line matched {regex.pattern!r} on {self.net} within '
                    f'{timeout:g}s ({len(seen)} lines read{tail})', seen)

    # -- writing --------------------------------------------------------

    def write(self, data: Union[str, bytes], *, newline: bool = False) -> int:
        """Write to the device. ``newline=True`` appends the net's line ending.

        Takes this console's write lease (held for 30 s after the last write).
        Raises :class:`ConsoleWriteInUse` while another client holds it.
        """
        body = {'holder': self.holder, 'newline': bool(newline)}
        if isinstance(data, (bytes, bytearray)):
            body['data_hex'] = bytes(data).hex()
        else:
            body['text'] = str(data)
        return int(self._request('POST', self._url('/write'), body)['written'])

    def send(self, text: str) -> int:
        """``write(text, newline=True)``: one command line."""
        return self.write(text, newline=True)

    def release(self) -> bool:
        """Give up the write lease now instead of letting it expire."""
        return bool(self._request('POST', self._url('/write'),
                                  {'holder': self.holder, 'release': True}).get('released'))

    def __repr__(self):
        return f'<Console net={self.net!r} cursor={self._cursor}>'


# ---------------------------------------------------------------------------
# Pausing a capture around a raw open of the port
# ---------------------------------------------------------------------------

def pause_capture(net: str, *, device_path: Optional[str] = None,
                  reason: str = '', base_url: str = DEFAULT_URL) -> Optional[str]:
    """Ask the box to release *net*'s port if a console capture holds it.

    Returns the lease to pass to :func:`resume_capture`, or None when the
    box has no console service. Never raises: on any failure the caller opens
    the port exactly as it did before captures existed. The lease is tied to
    this process, so the box resumes the capture when the process exits even
    if resume_capture is never called.
    """
    import uuid
    lease = f'pid:{os.getpid()}:{uuid.uuid4().hex[:8]}'
    body = {'lease': lease, 'pid': os.getpid(), 'reason': reason or f'script pid {os.getpid()}'}
    if device_path:
        body['device_path'] = device_path
    url = f'{base_url.rstrip("/")}/console/{urllib.parse.quote(net, safe="")}/pause'
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            resp.read()
    except Exception:  # noqa: BLE001 -- best effort by design
        return None
    return lease


def resume_capture(net: str, lease: Optional[str], *, base_url: str = DEFAULT_URL) -> None:
    """Release a lease from :func:`pause_capture`. Never raises."""
    if not lease:
        return
    url = f'{base_url.rstrip("/")}/console/{urllib.parse.quote(net, safe="")}/resume'
    req = urllib.request.Request(url, data=json.dumps({'lease': lease}).encode(),
                                 method='POST', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            resp.read()
    except Exception:  # noqa: BLE001
        pass
