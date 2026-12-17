# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
WebSocket client for interactive UART communication.

This module provides a WebSocket-based client for bidirectional UART communication
with the box Python container.
"""
import sys
import threading
import time

# Guarded exactly as cli/status.py guards them. These are POSIX-only, and an
# unconditional import made this module -- and so `lager uart` in interactive
# mode -- a hard ImportError on Windows. CI is ubuntu-only, so no test catches
# it; the sentinel is checked in _setup_terminal() below.
try:
    _TERMIOS_IMPORT_FAILED = False
    import termios
    import tty
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - platform-dependent
    _TERMIOS_IMPORT_FAILED = exc

import select
import os
import re
from typing import Optional
import socketio
import click

# How long to wait for the box's `uart_connected` after sending start_uart.
# Must comfortably exceed a device re-enumeration, which the box will sit
# through for up to its own UART_RECONNECT_TIMEOUT (60s) before failing the
# open. Giving up early is not free: the box may register the session just
# after we stop listening, leaving it holding the net for a client that is
# already gone.
START_TIMEOUT = 15.0

# How long a disconnect may wait for the box to finish the WebSocket close
# handshake. engine.io's disconnect() sends its CLOSE packet, then waits up to
# websocket-client's fixed 3s for the peer's close frame. The box's werkzeug
# server never sends one: it reads the client's close frame as a malformed HTTP
# request. So every exit cost the full 3s. Nothing after the CLOSE packet tells
# the box anything new, and process exit closes the TCP socket regardless.
DISCONNECT_TIMEOUT = 0.5

# ANSI CSI sequences (colour, cursor moves) a device may wrap its echo in.
_ANSI_RE = re.compile(rb'\x1b\[[0-9;?]*[A-Za-z]')

# Last character of a prompt the device may redraw in front of its echo
# (`compat> cmd`, `root# cmd`, `[cli]: cmd`).
_PROMPT_ENDS = (b'>', b'#', b'$', b':', b']')


def _normalize_echo(data: bytes) -> bytes:
    """`data` without ANSI escapes or CR/LF, for comparing against a command."""
    return _ANSI_RE.sub(b'', bytes(data)).replace(b'\r', b'').replace(b'\n', b'')


def _is_echo_of(line: bytes, cmd: bytes) -> bool:
    """Whether `line` is the device echoing `cmd`, optionally after a prompt.

    Anything other than a prompt in front of the command makes it a real
    reply: `ERR $?` is output, not an echo of `$?`.
    """
    seen = _normalize_echo(line)
    if not cmd or not seen.endswith(cmd):
        return False
    prompt = seen[:len(seen) - len(cmd)].rstrip(b' ')
    return not prompt or prompt[-1:] in _PROMPT_ENDS


def disconnect_bounded(sio, timeout: float = DISCONNECT_TIMEOUT) -> None:
    """Disconnect `sio`, waiting at most `timeout` seconds for it to finish.

    The disconnect runs on a daemon thread, so a peer that never completes the
    close handshake cannot hold the CLI open. Errors are swallowed: the caller
    is already on its way out.
    """
    def _disconnect():
        try:
            sio.disconnect()
        except (Exception, KeyboardInterrupt):
            pass

    worker = threading.Thread(target=_disconnect, daemon=True)
    worker.start()
    worker.join(timeout)


class UARTWebSocketClient:
    """WebSocket client for interactive UART sessions."""

    def __init__(self, box_url: str, netname: str, overrides: dict, interactive: bool = True,
                 box_label: Optional[str] = None, expect_echo: bool = True,
                 duration: Optional[float] = None, until=None,
                 max_bytes: Optional[int] = None, send: Optional[str] = None):
        """
        Initialize UART WebSocket client.

        Args:
            box_url: Box WebSocket URL (e.g., ws://box:9000)
            netname: Name of the UART net
            overrides: Parameter overrides (baudrate, parity, etc.)
            interactive: Enable interactive mode (bidirectional, requires TTY)
            box_label: The --box the user typed, for actionable error hints
            expect_echo: The device echoes each command back, so hide that
                echo. False (--no-echo) shows every received line.
            duration: Read-only: stop after this many seconds of reading.
            until: Read-only: a compiled regex; stop once the received text
                matches it. With ``duration``, no match in time exits
                ``exit_codes.TIMEOUT``.
            max_bytes: Read-only: stop after printing this many bytes.
            send: Read-only: a line to write (plus the line ending) once the
                session is up, before reading.
        """
        self.box_url = box_url
        self.netname = netname
        self.overrides = overrides
        self.interactive = interactive
        # The --box the user typed, purely so an "in use" error can name the
        # exact take-over command. None (older callers) drops the --box from
        # the hint rather than guessing a name.
        self.box_label = box_label
        self.connected = False
        self.uart_active = False
        # Whether we ever sent start_uart. Teardown keys off this rather than
        # uart_active: if the box registers the session just after our start
        # deadline, uart_active is still False but the box IS holding the net,
        # so it still needs a stop_uart.
        self.start_emitted = False
        self.stop_event = threading.Event()
        self.old_tty_settings = None
        self.line_buffer = bytearray()  # Buffer for backspace support
        # JSON output mode, read-only: collect what arrives and print one
        # object at the end (see connect_uart_readonly), not a live stream.
        from ...output import errors_as_json
        self.capture = (not interactive) and errors_as_json()
        self.captured = bytearray()
        self.session_info = {}
        # The box's `error` event, or another failure, in capture mode.
        self.failure = None
        # The box's refusal (reason 'policy_denied' or 'safety_*'), if any.
        self.policy_denied = None
        # True once a failure was printed (an envelope from connection_error).
        self.failure_shown = False
        self.output_lock = threading.Lock()  # Lock for stdout access
        self.expect_echo = expect_echo
        self.suppress_next_line = False  # Suppress device echo of command
        self.echo_buffer = bytearray()  # Bytes held while they may be the echo
        self.pending_echo = b''  # The command whose echo we are waiting for

        # Bounds that let a script or agent read a port and get its prompt
        # back. None means unbounded: read until Ctrl+C, as before.
        self.duration = duration
        self.until = until
        self.max_bytes = max_bytes
        self.send = send
        self.bytes_seen = 0
        self.matched = False
        # Why a bounded read stopped: 'match', 'max_bytes' or 'duration'.
        # None when the box ended the session (disconnect, error, stop).
        self.stop_reason = None
        # Received text the `until` pattern is matched against; capped so a
        # long read cannot grow it without bound.
        self.match_window = ''

        # Convert line_ending string to bytes
        line_ending = overrides.get('line_ending', 'lf')
        self.line_ending_bytes = {
            'lf': b'\n',
            'crlf': b'\r\n',
            'cr': b'\r'
        }.get(line_ending, b'\n')

        # Create SocketIO client
        self.sio = socketio.Client(
            # Ctrl+C belongs to the CLI. With the default (True), engine.io
            # installs a process-wide SIGINT handler that disconnects every
            # client before KeyboardInterrupt is raised, so our own teardown
            # finds the socket gone and never tells the box to stop.
            handle_sigint=False,
            logger=False,
            engineio_logger=False,
            reconnection=False
        )

        # Register event handlers
        self.sio.on('connect', self._on_connect, namespace='/uart')
        self.sio.on('disconnect', self._on_disconnect, namespace='/uart')
        self.sio.on('connected', self._on_connected, namespace='/uart')
        self.sio.on('uart_connected', self._on_uart_connected, namespace='/uart')
        self.sio.on('uart_data', self._on_uart_data, namespace='/uart')
        self.sio.on('uart_status', self._on_uart_status, namespace='/uart')
        self.sio.on('uart_stopped', self._on_uart_stopped, namespace='/uart')
        self.sio.on('error', self._on_error, namespace='/uart')

    def _on_connect(self):
        """Handle WebSocket connection."""
        self.connected = True
        # Don't print here - wait for uart_connected

    def _on_disconnect(self):
        """Handle WebSocket disconnection."""
        self.connected = False
        self.uart_active = False
        self.stop_event.set()

    def _on_connected(self, data):
        """Handle initial connection acknowledgment."""
        # Server is ready, now start UART
        pass

    def _on_uart_connected(self, data):
        """Handle UART connection success."""
        self.uart_active = True
        # Print connection message
        device_path = data.get('device_path', 'unknown')
        baudrate = data.get('baudrate', 'unknown')
        self.session_info = {'device_path': device_path, 'baudrate': baudrate}
        if self.capture:
            return
        mode = 'interactive' if self.interactive else 'read-only'
        msg = f"\033[32mConnected to {device_path} at {baudrate} baud [{mode}]\033[0m\r\n"
        sys.stderr.buffer.write(msg.encode())
        sys.stderr.buffer.flush()  # Flush immediately to ensure message appears first
        msg = "\033[33mPress Ctrl+C to disconnect\033[0m\r\n\n"
        sys.stderr.buffer.write(msg.encode())
        sys.stderr.buffer.flush()  # Flush immediately
        if self.interactive:
            with self.output_lock:
                msg = ">> "
                sys.stdout.buffer.write(msg.encode())
                sys.stdout.buffer.flush()

    def _on_uart_data(self, data):
        """Handle incoming UART data."""
        try:
            hex_data = data.get('data', '')
            if hex_data:
                # Convert hex string to bytes
                bytes_data = bytes.fromhex(hex_data)

                # Under the lock, so the stdin thread cannot re-arm the echo
                # filter between filtering and writing.
                with self.output_lock:
                    if self.stop_event.is_set() and self._bounded():
                        # A bound was already reached; drop what trails it.
                        return
                    if self.suppress_next_line:
                        bytes_data = self._filter_echo(bytes_data)
                    if self.max_bytes is not None:
                        bytes_data = bytes_data[:max(0, self.max_bytes - self.bytes_seen)]
                    if bytes_data and self.capture:
                        self.captured.extend(bytes_data)
                        self.bytes_seen += len(bytes_data)
                    elif bytes_data:
                        sys.stdout.buffer.write(bytes_data)
                        sys.stdout.buffer.flush()
                        self.bytes_seen += len(bytes_data)
                    self._check_bounds(bytes_data)
        except Exception as e:
            click.secho(f"\nError processing UART data: {e}", fg='red', err=True)

    _MATCH_WINDOW = 65536

    def _bounded(self) -> bool:
        return (self.duration is not None or self.until is not None
                or self.max_bytes is not None)

    def _check_bounds(self, data: bytes) -> None:
        """Stop the session once ``--until`` matches or ``--max-bytes`` is met."""
        if self.until is not None and data:
            self.match_window = (self.match_window
                                 + data.decode('utf-8', errors='replace'))[-self._MATCH_WINDOW:]
            if self.until.search(self.match_window):
                self.matched = True
                self.stop_reason = 'match'
                self.stop_event.set()
                return
        if self.max_bytes is not None and self.bytes_seen >= self.max_bytes:
            self.stop_reason = 'max_bytes'
            self.stop_event.set()

    def bounded_exit_code(self) -> int:
        """The exit code of a read that ended on its own (no error)."""
        from ... import exit_codes
        if self.policy_denied is not None:
            return exit_codes.POLICY_DENIED
        if self.stop_reason is None:
            # The box ended the session before any bound was reached; its
            # error (if any) is already on stderr.
            return exit_codes.FAILURE
        if self.until is not None and not self.matched:
            # The pattern never appeared: the caller asked for it, so this is
            # the failure it needs to see, not a quiet success.
            return exit_codes.TIMEOUT
        return exit_codes.OK

    def _filter_echo(self, data: bytes) -> bytes:
        """Strip the device's echo of the last command; return the bytes to print.

        Called with output_lock held while suppress_next_line is set. Only a
        line that actually is the command (ignoring CR/LF, ANSI escapes and a
        leading prompt) is dropped, so a device that does not echo keeps its
        reply. Bytes are held back only while they could still turn out to be
        the echo; anything else ends suppression and is printed at once, so a
        reply without a line ending is never hidden.
        """
        self.echo_buffer.extend(data)
        buf = bytes(self.echo_buffer)
        # Line endings left over from the previous reply are not the echo.
        body = buf.lstrip(b'\r\n')
        lead = buf[:len(buf) - len(body)]
        end = next((i for i, b in enumerate(body) if b in b'\r\n'), None)
        if end is None:
            if (self.pending_echo.startswith(_normalize_echo(body))
                    or _is_echo_of(body, self.pending_echo)):
                # May still be the echo: hold it until its line ends.
                self.echo_buffer = bytearray(body)
                return lead
            out = buf
        elif _is_echo_of(body[:end], self.pending_echo):
            # The echo: drop it and its first line ending.
            out = lead + body[end + 1:]
        else:
            out = buf
        self._clear_echo_filter()
        return out

    def _clear_echo_filter(self):
        self.suppress_next_line = False
        self.echo_buffer.clear()
        self.pending_echo = b''

    def _arm_echo_filter(self, cmd: bytes):
        """Expect the device to echo `cmd` next (no-op under --no-echo)."""
        if not self.expect_echo:
            return
        with self.output_lock:
            # A fragment still held from the previous command was not its
            # echo after all; show it rather than lose it.
            if self.suppress_next_line and self.echo_buffer:
                sys.stdout.buffer.write(bytes(self.echo_buffer))
                sys.stdout.buffer.flush()
            self._clear_echo_filter()
            self.pending_echo = bytes(cmd)
            self.suppress_next_line = True

    def _on_uart_status(self, data):
        """Handle box-side session status (device re-enumeration healing).

        Purely informational: the box is re-resolving/reopening the device and
        the session stays alive, so this must NOT set stop_event. Boxes
        predating the event never send it.
        """
        status = (data or {}).get('status')
        if status == 'reconnecting':
            msg = "\r\n\033[33m[UART device disconnected - reconnecting...]\033[0m\r\n"
        elif status == 'reconnected':
            device_path = (data or {}).get('device_path', 'device')
            msg = f"\033[32m[reconnected to {device_path}]\033[0m\r\n"
        else:
            return
        if self.capture:
            from ...output import warn
            import re as _re
            warn(_re.sub(r"\033\[[0-9;]*m|[\r\n\[\]]", "", msg).strip())
            return
        sys.stderr.buffer.write(msg.encode())
        sys.stderr.buffer.flush()

    def _on_uart_stopped(self, data):
        """Handle UART stop confirmation."""
        self.uart_active = False
        self.stop_event.set()

    def _on_error(self, data):
        """Handle error messages."""
        message = data.get('message', 'Unknown error')
        from ...agent.policy import is_refusal_reason
        if is_refusal_reason(data.get('reason')):
            # Exit 11, not 1: the bench policy or the net's safety limits
            # refused the write. See cli.agent.policy for the same mapping
            # on HTTP responses.
            self.policy_denied = data
        if self.capture:
            fixes = []
            if data.get('code') == 'net_in_use':
                holder = data.get('held_by') or data.get('netname') or self.netname
                fix = f"lager uart {holder} --force"
                fixes.append(fix + (f" --box {self.box_label}" if self.box_label else ""))
            self.failure = (message, fixes)
            self.stop_event.set()
            return
        click.secho(f"\n\033[31mError: {message}\033[0m", err=True)
        # A held net is recoverable, so say how. The box sends 'code' so the
        # hint can carry the --box the user typed, which the box cannot know;
        # a box too old to send it just yields the bare message above.
        if data.get('code') == 'net_in_use':
            # 'held_by' names the net holding the device. When two nets share
            # one device it differs from the requested net, and releasing the
            # requested net would free nothing, so the hint names the holder.
            netname = data.get('held_by') or data.get('netname') or self.netname
            cmd = f"lager uart {netname} --force"
            if self.box_label:
                cmd += f" --box {self.box_label}"
            click.secho(f"To take over the net: {cmd}", err=True)
        self.stop_event.set()

    def _setup_terminal(self):
        """Set terminal to cbreak mode for character-by-character input."""
        # Only set cbreak mode for interactive sessions
        if self.interactive and sys.stdin.isatty():
            # Raised OUTSIDE the try below on purpose: that block swallows
            # everything, so a NameError from the missing import would degrade
            # silently into a line-buffered session that looks like a UART
            # fault. Fail with something the user can act on instead.
            if _TERMIOS_IMPORT_FAILED:
                from ...errors import LagerError
                raise LagerError(
                    'Interactive UART needs a POSIX terminal.',
                    cause=f'termios/tty are unavailable on {sys.platform}.',
                    fixes=['Run this from WSL, macOS, or Linux.'],
                    raw=_TERMIOS_IMPORT_FAILED,
                )
            try:
                fd = sys.stdin.fileno()
                self.old_tty_settings = termios.tcgetattr(fd)
                tty.setcbreak(fd)
            except Exception:
                self.old_tty_settings = None

    def _restore_terminal(self):
        """Restore terminal to original settings."""
        if self.old_tty_settings and sys.stdin.isatty():
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self.old_tty_settings)
            except Exception:
                pass

    def _read_stdin_thread(self):
        """Thread to read from stdin and send to UART with local line editing."""
        fd_in = sys.stdin.fileno()

        while not self.stop_event.is_set() and self.uart_active:
            try:
                # Check if stdin has data
                readable, _, _ = select.select([fd_in], [], [], 0.1)
                if not readable:
                    continue

                # Read character(s)
                data = os.read(fd_in, 1024)
                if not data:
                    break

                # Process each character
                for byte in data:
                    # Ctrl+C (0x03) - exit
                    if byte == 0x03:
                        self.stop_event.set()
                        return

                    # Backspace/Delete (0x7F or 0x08)
                    elif byte == 0x7F or byte == 0x08:
                        if len(self.line_buffer) > 0:
                            # Remove last character from buffer
                            self.line_buffer.pop()
                            # Display backspace visually (move back, erase, move back)
                            with self.output_lock:
                                sys.stdout.buffer.write(b'\b \b')
                                sys.stdout.buffer.flush()
                            # Don't send to device - handle locally only

                    # Enter (0x0D or 0x0A)
                    elif byte == 0x0D or byte == 0x0A:
                        # Send buffered line + configured line ending to UART
                        if self.line_buffer:
                            # Armed before sending, so a fast echo cannot
                            # arrive ahead of the filter.
                            self._arm_echo_filter(bytes(self.line_buffer))
                            line_to_send = self.line_buffer + self.line_ending_bytes
                            hex_data = line_to_send.hex()
                            self.sio.emit('uart_write', {'data': hex_data}, namespace='/uart')
                            self.line_buffer.clear()
                        else:
                            # Empty line, just send configured line ending
                            hex_data = self.line_ending_bytes.hex()
                            self.sio.emit('uart_write', {'data': hex_data}, namespace='/uart')
                        # Display newline locally
                        with self.output_lock:
                            sys.stdout.buffer.write(b'\n')
                            sys.stdout.buffer.flush()

                    # Regular printable character
                    else:
                        # Add to buffer and echo locally
                        self.line_buffer.append(byte)
                        with self.output_lock:
                            sys.stdout.buffer.write(bytes([byte]))
                            sys.stdout.buffer.flush()

            except Exception as e:
                click.secho(f"\nError reading stdin: {e}", fg='red', err=True)
                break

    def connect_and_run(self):
        """Connect to WebSocket and run interactive UART session."""
        try:
            # Set terminal to cbreak mode
            self._setup_terminal()

            # Connect to WebSocket
            from ...gateway_auth import auth_headers_for_url, ws_handshake_recovery
            headers = auth_headers_for_url(self.box_url)
            for attempt in (0, 1):
                try:
                    self.sio.connect(
                        self.box_url,
                        namespaces=['/uart'],
                        wait_timeout=10,
                        headers=headers
                    )
                    break
                except Exception as e:
                    # The handshake exception hides the HTTP response, so
                    # probe the box over HTTP: a gated box's first contact
                    # records the mapping and hands back the token for one
                    # retry; a genuine denial shows the actionable error.
                    # Preserve the return-code contract (don't sys.exit /
                    # .die here): the caller relies on the return value and
                    # the finally-block terminal restore below.
                    retry_headers, denial = ws_handshake_recovery(self.box_url, headers)
                    if denial is not None:
                        denial.show()
                        self.failure_shown = True
                        return 1
                    if attempt == 0 and retry_headers:
                        headers = retry_headers
                        continue
                    from ...errors import connection_error
                    from urllib.parse import urlparse
                    host = urlparse(self.box_url).hostname or self.box_url
                    err = connection_error(e, host=host)
                    err.show()
                    self.failure_shown = True
                    # 4 for an unreachable box, 5 for a timeout, as for
                    # every other command that cannot reach the box.
                    return err.exit_code

            # Start UART session
            self.sio.emit('start_uart', {
                'netname': self.netname,
                'overrides': self.overrides
            }, namespace='/uart')
            self.start_emitted = True

            # Wait for UART to become active. Generous, because the box may be
            # waiting on an adapter that is still re-enumerating — its own
            # reconnect budget is 60s (UART_RECONNECT_TIMEOUT). At the old 5s
            # we gave up on starts that were about to succeed, and the session
            # the box then registered had no client left to read it.
            timeout = START_TIMEOUT
            while not self.uart_active and not self.stop_event.is_set() and timeout > 0:
                self.sio.sleep(0.1)
                timeout -= 0.1

            if not self.uart_active:
                if not self.stop_event.is_set():
                    # stop_event set means an `error` event already said why,
                    # and that message is the useful one.
                    if self.capture:
                        self.failure = (f"the box did not start the UART session within "
                                        f"{int(START_TIMEOUT)}s", [])
                    else:
                        click.secho(
                            f"Error: the box did not start the UART session within "
                            f"{int(START_TIMEOUT)}s", fg='red', err=True)
                return 1

            # Start stdin reading thread only for interactive mode
            if self.interactive:
                stdin_thread = threading.Thread(target=self._read_stdin_thread, daemon=True)
                stdin_thread.start()
            elif self.send is not None:
                line = self.send.encode() + self.line_ending_bytes
                self.sio.emit('uart_write', {'data': line.hex()}, namespace='/uart')

            # Wait for stop event, or for --duration to run out.
            deadline = (time.monotonic() + self.duration
                        if self.duration is not None else None)
            while not self.stop_event.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    self.stop_reason = 'duration'
                    break
                self.sio.sleep(0.05)

            if self._bounded():
                with self.output_lock:
                    # Freeze output before teardown: data that arrives while
                    # the session closes is not part of the bounded read.
                    self.stop_event.set()
                return self.bounded_exit_code()
            return 0

        except KeyboardInterrupt:
            click.secho('\n\033[31mDisconnected\033[0m', err=True)
            return 0
        except click.ClickException:
            # An actionable LagerError (e.g. no termios in _setup_terminal):
            # let Click show it whole, with its cause and fixes.
            raise
        except Exception as e:
            if self.capture:
                self.failure = (str(e), [])
            else:
                click.secho(f"\nError: {str(e)}", fg='red', err=True)
            return 1
        finally:
            # Order matters. Releasing the box-side session used to live on the
            # normal path only, so a KeyboardInterrupt skipped it entirely and
            # left the net's release to the socket.io disconnect alone -- and
            # the terminal was restored *first*, so the user saw what looked
            # like a returned prompt while teardown was still pending and would
            # reasonably Ctrl-C the "hung" process, killing the disconnect too.
            # Both now happen here, socket first, on every exit path.
            self._release_box_session()
            self._restore_terminal()

    def _release_box_session(self):
        """Give the box back the net, then close the socket.

        Sends stop_uart whenever start_uart went out -- not just when
        uart_connected came back -- so a session the box registered after our
        start deadline is not left holding the net for a departed client.

        Swallows KeyboardInterrupt as well as Exception: we are already on the
        way out, and a second Ctrl-C landing mid-teardown must not skip the
        disconnect. On a box without the read loop's client-liveness check,
        that disconnect is the only thing that frees the net.
        """
        if not self.connected:
            return
        if self.start_emitted:
            try:
                self.sio.emit('stop_uart', namespace='/uart')
                # Let it flush before we tear the transport down under it.
                self.sio.sleep(0.2)
            except (Exception, KeyboardInterrupt):
                pass
        try:
            disconnect_bounded(self.sio)
        except (Exception, KeyboardInterrupt):
            pass


def connect_uart_interactive(box_url: str, netname: str, overrides: dict,
                             box_label: Optional[str] = None,
                             expect_echo: bool = True) -> int:
    """
    Connect to interactive UART session via WebSocket.

    Args:
        box_url: Box WebSocket URL (e.g., ws://box:9000)
        netname: Name of the UART net
        overrides: Parameter overrides
        box_label: The --box the user typed, for actionable error hints
        expect_echo: The device echoes each command (False for --no-echo)

    Returns:
        Exit code (0 for success, non-zero for error)
    """
    client = UARTWebSocketClient(box_url, netname, overrides, interactive=True,
                                 box_label=box_label, expect_echo=expect_echo)
    return client.connect_and_run()


def connect_uart_readonly(box_url: str, netname: str, overrides: dict,
                          box_label: Optional[str] = None,
                          duration: Optional[float] = None, until=None,
                          max_bytes: Optional[int] = None,
                          send: Optional[str] = None) -> int:
    """
    Connect to read-only UART session via WebSocket.

    Args:
        box_url: Box WebSocket URL (e.g., ws://box:9000)
        netname: Name of the UART net
        overrides: Parameter overrides
        box_label: The --box the user typed, for actionable error hints

    Returns:
        Exit code (0 for success, non-zero for error)
    """
    client = UARTWebSocketClient(box_url, netname, overrides, interactive=False,
                                 box_label=box_label, duration=duration, until=until,
                                 max_bytes=max_bytes, send=send)
    code = client.connect_and_run()
    if client.capture:
        _finish_capture(client, code)
    return code


def _finish_capture(client, code: int) -> None:
    """JSON mode: print what the read collected as one object, or the envelope."""
    from ... import exit_codes
    from ...errors import die
    from ...output import emit
    text = client.captured.decode('utf-8', errors='replace')
    if client.failure_shown:
        return
    if client.failure is not None:
        message, fixes = client.failure
        die(message, fixes=fixes, exit_code=code if code in exit_codes.NAMES and code
            else exit_codes.FAILURE)
    if code == exit_codes.TIMEOUT:
        tail = text[-2000:]
        die("the --until pattern did not appear before --duration ended.",
            cause=f"Read {client.bytes_seen} bytes. The last of them: {tail!r}",
            exit_code=exit_codes.TIMEOUT)
    if code != 0:
        die("the box ended the UART session before the read finished.",
            cause=f"Read {client.bytes_seen} bytes." if client.bytes_seen else None)
    out = {"netname": client.netname, **client.session_info, "output": text,
           "bytes": client.bytes_seen, "stopped_by": client.stop_reason}
    if client.until is not None:
        out["matched"] = bool(client.matched)
    emit(out)
