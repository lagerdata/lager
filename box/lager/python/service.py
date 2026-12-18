# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.python.service - Python Execution HTTP Service

Provides HTTP endpoints for executing Python scripts on the box.
This service runs on port 5000 alongside the debug service (port 8765).

Migrated from gateway/controller/controller/application/views/run.py (legacy, removed)

Endpoints:
- POST /python - Execute a Python script
- POST /python/kill - Kill a running Python process

Migrated from: gateway/controller (legacy, removed)
Now runs in: box/python container (port 5000)
"""

import json
import logging
import re
import select
import signal
import socket
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs
import io

# Multipart parsing, formerly cgi.FieldStorage. PEP 594 removed `cgi` in
# Python 3.13, which made this whole module unimportable there -- so the box's
# python service could not start at all on 3.13+, and the box unit suite could
# not even be collected.
#
# werkzeug.sansio.multipart, NOT werkzeug.formparser. The high-level
# parse_form_data() decodes every non-file part as TEXT, and the `module` field
# is a raw zip posted with no filename (cli/commands/development/python.py
# appends ('module', zipped_folder) with no filename tuple, so it arrives as a
# non-file part). Measured on a 1024-byte binary payload, parse_form_data
# returned a str with 512 bytes replaced by U+FFFD and raised nothing -- it
# would have silently corrupted every directory upload. The sansio decoder is
# byte-exact and preserves repeated field names.
#
# Werkzeug is already present: the box installs Flask (box.Dockerfile), and
# test/requirements-unit.txt pulls it in via flask, so this adds no dependency
# and the box unit suite can exercise it in the gate.
from werkzeug.sansio.multipart import (
    Data,
    Epilogue,
    Field,
    File,
    MultipartDecoder,
)

from . import executor as _executor
from .executor import PythonExecutor, process_dir_for, resolve_lager_process_id, MAX_TIMEOUT, RUNNERS
from . import run_record
from ..binaries import store as binaries_store

from .exceptions import (
    PythonExecutionError,
    PipInstallError,
    MissingModuleFolderError,
    InvalidSignalError,
    LagerPythonInvalidProcessIdError,
    LagerPythonProcessNotFoundError,
)

logger = logging.getLogger(__name__)

# Service configuration
SERVICE_HOST = '0.0.0.0'  # Listen on all interfaces
SERVICE_PORT = 5000
SERVICE_VERSION = '1.0.0'

# Download allowlist lives in lager.binaries.store, shared with the :9000
# handlers so both servers enforce identical policy.
ALLOWED_DOWNLOAD_ROOTS = binaries_store.ALLOWED_DOWNLOAD_ROOTS

# The characters a header value cannot carry. A filename is allowed to contain
# all three, so a name read off disk is not a usable header value on its own.
# Everything else, spaces included, is left alone so a download keeps the name
# the user recognises.
_HEADER_UNSAFE_CHARS = re.compile(r'[\r\n"]')


def is_truthy_string(s):
    """Check if a string represents a truthy value"""
    # Handle file-like objects (BytesIO from cgi.FieldStorage)
    if hasattr(s, 'read'):
        try:
            s = s.read()
        except ValueError as e:
            # File might be closed, try to get value differently
            logger.warning(f"Could not read file-like object: {e}")
            return False
    if isinstance(s, bytes):
        s = s.decode()
    if not isinstance(s, str):
        logger.warning(f"is_truthy_string got unexpected type: {type(s)}")
        return False
    return s.lower() in ('true', '1', 'yes', 'on')


def peer_is_connected(sock):
    """
    Whether the client is still on the other end of ``sock``.

    Waiting for a write to fail is not good enough for us. Nothing gets
    written while a script is quiet -- our longer HIL tests are quiet for
    minutes at a time -- and even once something is written, TCP hides the
    first failure: the bytes land in the send buffer, the peer answers RST,
    and only the NEXT write raises. A disconnect could therefore go unnoticed
    for two keepalive intervals, and for all of that time the box-side script
    keeps driving the bench with nobody watching.

    So the connection is checked directly, on every idle tick of the streaming
    loop. POLLHUP/POLLERR mean it is gone outright. Readable-with-nothing-to-
    read means the peer sent FIN, which is what a killed CLI looks like: the
    client only ever writes its request body and then reads, and never
    half-closes, so an EOF here is unambiguous.

    Errs towards "still connected" on anything ambiguous. A false positive
    would abort a healthy run and force-kill the script mid-test, which is far
    worse than taking a little longer to notice a real disconnect.

    Args:
        sock: the connected socket

    Returns:
        bool: False only when the peer is definitely gone
    """
    try:
        poller = select.poll()
        poller.register(sock, select.POLLIN | select.POLLHUP | select.POLLERR)
        events = poller.poll(0)
    except (OSError, ValueError):
        # Socket already closed or otherwise unusable.
        return False

    if not events:
        return True

    _, revents = events[0]
    if revents & (select.POLLHUP | select.POLLERR):
        return False
    if revents & select.POLLIN:
        try:
            return bool(sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT))
        except (BlockingIOError, InterruptedError):
            # Readable but nothing to peek at yet; not evidence of a close.
            return True
        except OSError:
            # ECONNRESET and friends: the peer is gone.
            return False
    return True


class PythonServiceHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Python execution service"""

    def address_string(self):
        """Return raw IP instead of resolving hostname — avoids reverse DNS timeouts."""
        return self.client_address[0]

    def log_message(self, format, *args):
        """Override to use our logger"""
        logger.info(format % args)

    def send_json_response(self, status_code, data):
        """Send a JSON response, self-delimited by Content-Length.

        The Content-Length is the load-bearing part. Without it the body ends
        only when the socket closes, which is true today solely because nothing
        in box/ sets ``protocol_version`` and BaseHTTPRequestHandler therefore
        defaults to HTTP/1.0. That undeclared default is what lets the CLI's
        ``resp.json()`` on a ``stream=True`` response terminate at all -- an
        invariant nothing stated and nothing tested. ``Connection: close``
        states what we already do rather than adding anything.

        Length is taken from the ENCODED bytes: a non-ASCII payload -- a
        filename, a pip error, a lock holder -- makes len(str) and len(bytes)
        differ, and an over-long Content-Length hangs the client.
        """
        body = json.dumps(data, indent=2).encode('utf-8')
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        # Note: Do NOT set Lager-Output-Version for JSON responses
        # That header indicates streaming format which JSON responses don't use
        self.end_headers()

        self.wfile.write(body)

    def send_error_response(self, status_code, message):
        """Send error response"""
        self.send_json_response(status_code, {
            'error': message,
            'status': 'error'
        })

    def send_streaming_response(self, generator):
        """Send streaming response from generator.

        No Content-Length, and there cannot be one: the length is not known
        until the script exits. So this body stays delimited by the connection
        closing, and now says so instead of leaving it to the HTTP/1.0 default.
        That is also why ``protocol_version`` must not be raised to HTTP/1.1
        without adding chunked encoding here -- under 1.1 the connection would
        be kept alive and every streamed run would wait for an end that never
        comes. There is a test pinning it.
        """
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Lager-Output-Version', '1')
        self.send_header('Connection', 'close')
        self.end_headers()

        try:
            for chunk in generator:
                if not chunk:
                    # IDLE_TICK: the script has gone quiet and the generator
                    # handed control back so we can look at the client. There
                    # is nothing to write -- checking is the entire point.
                    if not peer_is_connected(self.connection):
                        logger.info("Client disconnected during streaming (peer closed)")
                        break
                    continue
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # Client disconnected (e.g., Ctrl+C on client side or pipeline closed)
                    logger.info("Client disconnected during streaming (broken pipe)")
                    break
        except BrokenPipeError:
            logger.info("Client disconnected during streaming")
        except Exception as e:
            logger.exception("Error during streaming", exc_info=e)
        finally:
            # Close the generator here rather than leaving it to garbage
            # collection. Closing runs its `finally`, which is what reaps the
            # child process when we broke out of the loop early on a client
            # disconnect. Relying on refcounting made teardown depend on when
            # the last reference happened to drop -- and under an exception
            # that reference can be held alive by the traceback, so the child
            # outlived the request. close() is idempotent and a no-op on a
            # generator that already ran to completion.
            close = getattr(generator, 'close', None)
            if close is not None:
                try:
                    close()
                except Exception:
                    logger.exception("Error closing output generator")

    # Filename suffixes that mark a part as a real file upload rather than a
    # form field. Kept as-is from the cgi implementation: the client posts the
    # script with a filename and the module zip WITHOUT one, so suffix -- not
    # the presence of a filename -- is what has always decided this.
    FILE_UPLOAD_SUFFIXES = ('.py', '.zip')

    @staticmethod
    def _boundary_from(content_type):
        """Extract the boundary from a Content-Type header, or None."""
        for param in content_type.split(';')[1:]:
            name, _, value = param.strip().partition('=')
            if name.lower() == 'boundary':
                return value.strip('"').encode('latin-1')
        return None

    def parse_multipart(self):
        """
        Parse multipart/form-data request.

        Returns:
            dict: field name -> bytes, io.BytesIO (for .py/.zip uploads), or a
                  list of bytes when the name repeats (args, env).

        The return SHAPE is the contract, and it is unchanged from the
        cgi.FieldStorage implementation this replaces -- downstream code in
        _handle_python_execute and _handle_binaries_add branches on all three
        forms (see is_truthy_string, get_field_value, and the
        `isinstance(module_zip, bytes)` rescue). Non-file parts stay BYTES:
        the `module` field is a raw zip posted without a filename, so decoding
        it to str would corrupt every directory upload.
        """
        content_type = self.headers.get('Content-Type', '')
        if not content_type.startswith('multipart/form-data'):
            logger.warning(f"Expected multipart/form-data, got: {content_type}")
            return {}

        boundary = self._boundary_from(content_type)
        if not boundary:
            logger.warning(f"multipart/form-data with no boundary: {content_type}")
            return {}

        try:
            content_length = self._content_length()
        except ValueError:
            logger.warning("multipart request with an invalid Content-Length")
            return {}
        logger.info(f"Parsing multipart request: type={content_type}, length={content_length}")

        # Read exactly Content-Length. NOT self.rfile.read() with no argument:
        # the client sends its body and then waits for the response, so a read
        # to EOF would block until it gave up or the socket died -- a deadlock,
        # not a slow path. That holds regardless of keep-alive. (The connection
        # is in fact HTTP/1.0 and closes after one response; an earlier version
        # of this comment claimed the opposite.)
        body = self.rfile.read(content_length) if content_length else b''
        if not body:
            # An empty body has no parts. Returning {} rather than falling
            # through: MultipartDecoder raises "cannot parse beyond
            # State.PREAMBLE" on empty input, and a bodyless request is a
            # client mistake to report as missing fields, not a parse error.
            logger.warning("multipart/form-data request with an empty body")
            return {}

        decoder = MultipartDecoder(boundary)
        decoder.receive_data(body)
        decoder.receive_data(None)

        # name -> list of (filename, bytes), preserving order and repeats.
        collected = []
        current = None
        while True:
            event = decoder.next_event()
            if event is None or isinstance(event, Epilogue):
                break
            if isinstance(event, (Field, File)):
                current = [event.name, getattr(event, 'filename', None), bytearray()]
                collected.append(current)
            elif isinstance(event, Data) and current is not None:
                current[2].extend(event.data)

        grouped = {}
        for name, filename, data in collected:
            grouped.setdefault(name, []).append((filename, bytes(data)))

        fields = {}
        # The uploaded script's own name, which the field shape below drops.
        # Only the run record reads it.
        self.upload_filenames = {
            key: parts[0][0] for key, parts in grouped.items()
            if len(parts) == 1 and parts[0][0]
        }
        for key, parts in grouped.items():
            if len(parts) > 1:
                # Repeated name (args, env): a list of raw values, as before.
                fields[key] = [data for _filename, data in parts]
                logger.info(f"  Field '{key}': list with {len(parts)} items")
                continue

            filename, data = parts[0]
            is_real_file = bool(filename) and filename.endswith(self.FILE_UPLOAD_SUFFIXES)
            if is_real_file:
                fields[key] = io.BytesIO(data)
                logger.info(f"  Field '{key}': file upload (filename={filename}, size={len(data)})")
            else:
                fields[key] = data
                logger.info(f"  Field '{key}': value={data!r} (type={type(data).__name__})")

        logger.info(f"Parsed fields: {list(fields.keys())}")
        return fields

    def _handle_download_file(self):
        """Handle file download requests"""
        import os
        import gzip
        from urllib.parse import urlparse, parse_qs

        # Parse query parameters
        parsed_url = urlparse(self.path)
        query_params = parse_qs(parsed_url.query)

        # Get filename from query parameter
        if 'filename' not in query_params:
            self.send_error_response(400, 'Missing filename parameter')
            return

        filename = query_params['filename'][0]

        try:
            abs_filename, file_size = binaries_store.resolve_download_path(filename)
        except binaries_store.StoreError as e:
            if e.status == 403:
                logger.warning(f"download-file: rejected path outside allowlist: {filename!r}")
            self.send_error_response(e.status, e.message)
            return

        try:
            # Send the file (NOT gzipped - the CLI will handle that if needed)
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            # Name the download after the path we actually resolved rather
            # than the raw query parameter -- ``abs_filename`` has been through
            # the allowlist check above, so it is what we are really sending.
            # The basename is still reduced; see ``_HEADER_UNSAFE_CHARS``.
            download_name = _HEADER_UNSAFE_CHARS.sub('_', os.path.basename(abs_filename))
            self.send_header('Content-Disposition', f'attachment; filename="{download_name}"')
            self.send_header('Content-Length', str(file_size))
            self.end_headers()

            # Stream file content
            with open(abs_filename, 'rb') as f:
                while True:
                    chunk = f.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

            logger.info(f"Successfully sent file: {abs_filename} ({file_size} bytes)")

        except Exception as e:
            logger.error(f"Error sending file {abs_filename}: {e}")
            # Can't send error response here - headers already sent
            # Client will see incomplete response

    def do_GET(self):
        """Handle GET requests"""
        if self.path == '/binaries/list':
            self._handle_binaries_list()
        elif self.path == '/health':
            self.send_json_response(200, {
                'status': 'healthy',
                'service': 'lager-python-box',
                'version': SERVICE_VERSION,
            })
        elif self.path == '/hello':
            # Return plain text for backwards compatibility with controller
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'Hello, world! Your box is connected.\n')
        elif self.path == '/version':
            # Return box version
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            version_info = f'lager-python-box {SERVICE_VERSION}\n'
            self.wfile.write(version_info.encode())
        elif self.path == '/cli-version':
            # Return CLI version stored by lager update command
            import os

            version_data = self._read_box_version()
            if version_data:
                self.send_json_response(200, version_data)
            else:
                self.send_error_response(404, 'Version file not found')
        elif self.path == '/status':
            # Return box status for control plane probing
            import os
            from lager.nets.constants import NetType

            version_data = self._read_box_version()
            version = version_data.get('box_version', 'unknown') if version_data else 'unknown'

            nets = []
            try:
                with open('/etc/lager/saved_nets.json', 'r') as f:
                    saved_nets = json.load(f)
                for net in saved_nets:
                    role = net.get('role', '')
                    try:
                        net_type = NetType.from_role(role).name
                    except (KeyError, ValueError):
                        net_type = role
                    nets.append({'name': net.get('name', ''), 'type': net_type})
            except (FileNotFoundError, json.JSONDecodeError, TypeError):
                pass

            self.send_json_response(200, {
                'healthy': True,
                'version': version,
                'nets': nets,
                'runRecords': {
                    'mode': run_record.read_mode(),
                    'outbox': run_record.outbox_size(),
                },
            })
        elif self.path == '/instruments/list':
            # Scan USB devices and return detected instruments. Arm detection
            # writes a G-code handshake at candidate ports, so log who asked:
            # the scan is never cached, and this is the only record of which
            # caller caused a given write.
            logger.info("instruments scan requested by %s", self.client_address[0])
            try:
                from lager.http_handlers.usb_scanner import list_instruments
                self.send_json_response(200, list_instruments())
            except Exception as e:
                logger.error("Instrument scan failed: %s", e)
                self.send_json_response(200, [])
        elif self.path == '/test-stream':
            # Test endpoint to verify streaming format works
            def test_generator():
                # Send a simple stdout message
                yield b'1 12 Hello world\n'
                # Send exit code 0
                yield b'- 1 0'
            self.send_streaming_response(test_generator())
        elif self.path == '/nets/list':
            # Return full saved net details (instrument, address, pin, role, etc.)
            try:
                with open('/etc/lager/saved_nets.json', 'r') as f:
                    nets = json.load(f)
                if not isinstance(nets, list):
                    nets = []
                self.send_json_response(200, nets)
            except (FileNotFoundError, json.JSONDecodeError, TypeError):
                self.send_json_response(200, [])
        elif self.path == '/lock':
            self._handle_lock_status()
        elif self.path.startswith('/download-file'):
            self._handle_download_file()
        elif self.path.startswith('/run-records/'):
            self._handle_run_record_get()
        elif self.path == '/run-records' or self.path.startswith('/run-records?'):
            self._handle_run_record_list()
        else:
            self.send_error_response(404, 'Not found')

    def _handle_run_record_get(self):
        """GET /run-records/<runId> - the final record of one run.

        Waits briefly for a run that is still finalizing: the client asks the
        moment it reads the exit frame. 202 if it is still open after that.
        """
        from urllib.parse import unquote, urlparse

        run_id = unquote(urlparse(self.path).path[len('/run-records/'):])
        status, record = run_record.load_final(run_id)
        if status == 200:
            self._send_record(record)
        elif status == 202:
            self.send_json_response(202, {'status': 'open', 'runId': run_id})
        else:
            self.send_error_response(404, f'No run record for {run_id}')

    def _handle_run_record_list(self):
        """GET /run-records?limit=N&before=SEQ - the newest final records, summarized.

        Newest first by boxSequence. ``before`` is the ``next`` value of the
        previous page. ``lager runs list`` reads this.
        """
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(self.path).query)
        params = {}
        for name, default in (('limit', run_record.LIST_DEFAULT), ('before', None)):
            raw = (query.get(name) or [None])[-1]
            if raw is None or raw == '':
                params[name] = default
                continue
            try:
                value = int(raw)
            except ValueError:
                value = -1
            if value < (1 if name == 'limit' else 0):
                self.send_error_response(
                    400, f"{name} must be a {'positive' if name == 'limit' else 'non-negative'} "
                         f"integer, got {raw!r}")
                return
            params[name] = value
        records, next_before = run_record.list_final(limit=params['limit'], before=params['before'])
        self._send_record({'records': records, 'next': next_before,
                           'keep': run_record.read_keep()})

    def _send_record(self, record):
        """Send a run record, gzip-compressed when the client accepts it.

        A record carries the box's whole net configuration, so on a bench with
        many nets it is tens of KB of very repetitive JSON. Over a VPN link
        that costs several extra round trips while TCP opens its window; gzip
        makes it a few KB. The JSON itself is unchanged: compression is the
        transfer only (Content-Encoding), which every HTTP client undoes
        before the caller sees the body. A client that does not send
        ``Accept-Encoding: gzip`` gets the plain body.
        """
        import gzip

        body = json.dumps(record, separators=(',', ':'), sort_keys=True).encode('utf-8')
        accept = self.headers.get('Accept-Encoding', '') or ''
        encodings = {part.split(';', 1)[0].strip().lower() for part in accept.split(',')}
        compress = 'gzip' in encodings
        if compress:
            body = gzip.compress(body, compresslevel=6)
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        if compress:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def _read_box_version(self):
        """Read box version from /etc/lager/version or fallback location.

        Returns dict with box_version, updater_version, raw keys, or None if not found.
        """
        import os

        version_file = '/etc/lager/version'
        if not os.path.exists(version_file):
            version_file = os.path.expanduser('~/box/.lager/version')

        if not os.path.exists(version_file):
            return None

        try:
            with open(version_file, 'r') as f:
                version_content = f.read().strip()
                if '|' in version_content:
                    box_version, updater_version = version_content.split('|', 1)
                else:
                    box_version = version_content
                    updater_version = None

                return {
                    'box_version': box_version,
                    'updater_version': updater_version,
                    'raw': version_content,
                }
        except Exception as e:
            logger.error(f"Error reading version file: {e}")
            return None

    def do_DELETE(self):
        """Handle DELETE requests"""
        try:
            from urllib.parse import urlparse, parse_qs, unquote
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith('/nets/'):
                name = unquote(path[len('/nets/'):])
                role = parse_qs(parsed.query).get('role', [None])[0]
                try:
                    with open('/etc/lager/saved_nets.json', 'r') as f:
                        nets = json.load(f)
                    if not isinstance(nets, list):
                        nets = []
                except (FileNotFoundError, json.JSONDecodeError, TypeError):
                    nets = []
                if role:
                    new_nets = [n for n in nets if not (n.get('name') == name and n.get('role') == role)]
                else:
                    new_nets = [n for n in nets if n.get('name') != name]
                if len(new_nets) == len(nets):
                    self.send_error_response(404, 'Net not found')
                    return
                tmp = '/etc/lager/saved_nets.json.tmp'
                with open(tmp, 'w') as f:
                    json.dump(new_nets, f, indent=2)
                import os
                os.replace(tmp, '/etc/lager/saved_nets.json')
                self.send_json_response(200, {'ok': True})
            else:
                self.send_error_response(404, 'Not found')
        except Exception as e:
            logger.exception("Unexpected error handling DELETE request", exc_info=e)
            self.send_error_response(500, f"Internal server error: {e}")

    def do_PUT(self):
        """Handle PUT requests"""
        try:
            from urllib.parse import urlparse, unquote
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith('/nets/'):
                name = unquote(path[len('/nets/'):])
                data, error = self._json_object_body(empty_ok=False)
                if error:
                    return
                if not data.get('name') or not data.get('role') or not data.get('instrument'):
                    self.send_error_response(400, 'name, role, and instrument are required')
                    return
                # Same save-time refusal as PUT /nets/<name> on the Flask app.
                from ..http_handlers.nets_handler import _ftdi_gpio_acbus_error
                error = _ftdi_gpio_acbus_error(data)
                if error:
                    self.send_error_response(400, error)
                    return
                try:
                    with open('/etc/lager/saved_nets.json', 'r') as f:
                        nets = json.load(f)
                    if not isinstance(nets, list):
                        nets = []
                except (FileNotFoundError, json.JSONDecodeError, TypeError):
                    nets = []
                # Remove old entry (handles renames too)
                nets = [n for n in nets if not (n.get('name') == name and n.get('role') == data.get('role'))]
                if data['name'] != name:
                    nets = [n for n in nets if n.get('name') != name]
                # Build mapping
                pin = data.get('pin', 0)
                mapping = {'net': data['name'], 'pin': pin, 'location': str(pin)}
                if data.get('address'):
                    mapping['device_override'] = data['address']
                if data.get('serial') is not None:
                    mapping['serial'] = data['serial']
                data['mappings'] = [mapping]
                data['scope_points'] = [[pin, str(pin)]]
                nets.append(data)
                tmp = '/etc/lager/saved_nets.json.tmp'
                with open(tmp, 'w') as f:
                    json.dump(nets, f, indent=2)
                import os
                os.replace(tmp, '/etc/lager/saved_nets.json')
                self.send_json_response(200, {'ok': True})
            else:
                self.send_error_response(404, 'Not found')
        except Exception as e:
            logger.exception("Unexpected error handling PUT request", exc_info=e)
            self.send_error_response(500, f"Internal server error: {e}")

    def do_POST(self):
        """Handle POST requests"""
        try:
            if self.path == '/python':
                self._handle_python_execute()
            elif self.path == '/python/kill':
                self._handle_python_kill()
            elif self.path == '/python/attach':
                self._handle_python_attach()
            elif self.path == '/python/continue':
                self._handle_python_continue()
            elif self.path == '/python/breakpoint':
                self._handle_python_breakpoint()
            elif self.path == '/test-execute':
                # Simple test endpoint: just run a hardcoded Python script
                self._handle_test_execute()
            elif self.path == '/lock':
                self._handle_lock_acquire()
            elif self.path == '/lock/heartbeat':
                self._handle_lock_heartbeat()
            elif self.path == '/unlock':
                self._handle_unlock()
            elif self.path == '/binaries/add':
                self._handle_binaries_add()
            elif self.path == '/binaries/remove':
                self._handle_binaries_remove()
            else:
                self.send_error_response(404, 'Not found')
        except PythonExecutionError as e:
            logger.error(f"Python execution error: {e}")
            self.send_error_response(422, str(e))
        except Exception as e:
            logger.exception("Unexpected error handling request", exc_info=e)
            self.send_error_response(500, f"Internal server error: {e}")

    # --- Lock endpoints ---
    #
    # All four endpoints delegate to lager.lock_state so the wire shape
    # is identical to the port-9000 Flask shim in
    # lager/http_handlers/lock_handler.py. Do NOT add bespoke lock logic
    # here; change lock_state.py instead.

    # Kept for backward compat — older code paths reference this attribute.
    # The module constant is the source of truth; we expose it on the
    # handler class so legacy `self.LOCK_FILE` references keep working
    # without monkey-patching surprises.
    from .. import lock_state as _lock_state
    LOCK_FILE = _lock_state.LOCK_FILE
    del _lock_state

    def _content_length(self):
        """The Content-Length header as a non-negative int.

        Raises ValueError for a value that is not an integer or is negative:
        a negative length would make ``rfile.read()`` wait for the client to
        close the connection.
        """
        length = int(self.headers.get('Content-Length', '0') or 0)
        if length < 0:
            raise ValueError('negative Content-Length')
        return length

    def _read_json_body(self):
        """Read and parse JSON from request body."""
        content_length = self._content_length()
        if content_length == 0:
            return {}
        body = self.rfile.read(content_length)
        return json.loads(body)

    def _lock_request_body(self):
        """Parse the JSON body for a lock-related POST.

        Returns (data, error). On failure, ``data`` is None and the
        error has already been sent to the client. Callers should
        early-return when ``error`` is True.

        Enforces dict shape: ``[]`` / ``"foo"`` / ``42`` / ``null`` are
        all valid JSON but downstream handlers do ``data.get(...)`` /
        ``data['holder_type']`` and would crash with a 500. Reject those
        early as 400.
        """
        return self._json_object_body()

    def _json_object_body(self, empty_ok=True):
        """Read the request body as a JSON object.

        Returns (data, error) like ``_lock_request_body``: on failure a 400
        has already been sent. An empty body means ``{}`` unless
        ``empty_ok`` is False. ValueError covers both a JSON syntax error and
        a body that is not UTF-8. The messages match the port-9000 routes
        (lager.http_handlers.request_body).
        """
        try:
            if not empty_ok and self._content_length() == 0:
                raise ValueError('empty body')
            data = self._read_json_body()
        except ValueError:
            self.send_error_response(400, 'Request body is not valid JSON')
            return None, True
        if not isinstance(data, dict):
            self.send_error_response(400, 'Request body must be a JSON object')
            return None, True
        return data, False

    def _handle_lock_status(self):
        """Handle GET /lock - Return lock status."""
        from .. import lock_state
        code, body = lock_state.status()
        # ``busy`` is a legacy field that older CLI versions still read.
        # Keep emitting ``false`` so a freshly deployed server doesn't
        # break an old client that hasn't been upgraded yet.
        body = dict(body)
        body.setdefault('busy', False)
        self.send_json_response(code, body)

    def _handle_lock_acquire(self):
        """Handle POST /lock - Lock the box for a user."""
        from .. import lock_state
        data, err = self._lock_request_body()
        if err:
            return
        # Distinguish "field absent" from "field present and null" so
        # lock_state can correctly pick the legacy default (eternal
        # user lock) for old `lager boxes lock` clients.
        holder_type = data['holder_type'] if 'holder_type' in data else lock_state._UNSET
        ttl_seconds = data['ttl_seconds'] if 'ttl_seconds' in data else lock_state._UNSET
        code, body = lock_state.acquire(
            user=data.get('user'),
            holder_type=holder_type,
            ttl_seconds=ttl_seconds,
        )
        self.send_json_response(code, body)

    def _handle_lock_heartbeat(self):
        """Handle POST /lock/heartbeat - Refresh the heartbeat for the current holder."""
        from .. import lock_state
        data, err = self._lock_request_body()
        if err:
            return
        code, body = lock_state.heartbeat(user=data.get('user'))
        self.send_json_response(code, body)

    def _handle_unlock(self):
        """Handle POST /unlock - Unlock the box."""
        from .. import lock_state
        data, err = self._lock_request_body()
        if err:
            return
        code, body = lock_state.release(
            user=data.get('user'),
            force=data.get('force', False),
        )
        self.send_json_response(code, body)

    # --- End lock endpoints ---

    def _handle_python_execute(self):
        """Handle POST /python - Execute Python script"""
        logger.info(f"Handling POST /python from {self.client_address}")

        try:
            fields = self.parse_multipart()
            logger.info(f"Parsed multipart fields: {list(fields.keys())}")
        except Exception as e:
            logger.exception("Failed to parse multipart form data", exc_info=e)
            self.send_error_response(400, f"Failed to parse request: {e}")
            return

        # Helper function to get string value from field (handles BytesIO)
        def get_field_value(field):
            if hasattr(field, 'read'):
                return field.read()
            return field

        # Parse request parameters
        detach = is_truthy_string(fields.get('detach', b'false'))
        stdout_is_stderr = is_truthy_string(fields.get('stdout_is_stderr', b'true'))
        timeout_val = get_field_value(fields.get('timeout', b'300'))
        if isinstance(timeout_val, bytes):
            timeout_val = timeout_val.decode('utf-8', errors='replace')
        # A timeout that is not a non-negative integer is a client error: int()
        # used to raise into do_POST's catch-all (a 500), and a negative value
        # reached /usr/bin/timeout, which rejects it, so the job died at once
        # with exit 125 and no word about why.
        try:
            timeout = int(timeout_val)
        except (TypeError, ValueError):
            timeout = None
        if timeout is None or timeout < 0:
            self.send_error_response(
                400, f"timeout must be a non-negative integer, got {timeout_val!r}")
            return

        # How to run the upload: absent = execute it (today's behavior);
        # "pytest" = run pytest over it with lager.testing loaded. Anything
        # else is refused rather than silently run the old way.
        runner = get_field_value(fields.get('runner'))
        if isinstance(runner, bytes):
            runner = runner.decode('utf-8', errors='replace')
        runner = runner or None
        if runner is not None and runner not in RUNNERS:
            self.send_error_response(
                400, f"runner must be one of {', '.join(RUNNERS)}, got {runner!r}")
            return

        # Bench policy: may a script run at all, and for how long? Judged on
        # the timeout the box will actually enforce (0 = none). Refused here,
        # before anything is uploaded or recorded as a run.
        from lager import policy
        enforced = run_record.effective_timeout(timeout, detach, MAX_TIMEOUT)
        try:
            policy.check_python(enforced or None)
        except policy.PolicyDenied as refused:
            logger.warning(str(refused))
            self.send_json_response(403, refused.as_dict())
            return

        # Get script/module files
        script_file = fields.get('script')
        module_zip = fields.get('module')

        # Ensure script_file and module_zip are file-like objects (BytesIO)
        # This handles edge cases where the file detection logic in parse_multipart
        # doesn't properly identify the upload as a "real file"
        if script_file and isinstance(script_file, bytes):
            script_file = io.BytesIO(script_file)
        if module_zip and isinstance(module_zip, bytes):
            module_zip = io.BytesIO(module_zip)

        # Get arguments - need to handle BytesIO objects
        args = fields.get('args', [])
        if not isinstance(args, list):
            args = [args]
        # Convert BytesIO objects to bytes
        args = [get_field_value(a) for a in args]

        # Get environment variables
        env_vars = fields.get('env', [])
        if not isinstance(env_vars, list):
            env_vars = [env_vars]
        # Convert BytesIO objects to strings
        env_vars_processed = []
        for e in env_vars:
            val = get_field_value(e)
            if isinstance(val, bytes):
                val = val.decode()
            env_vars_processed.append(val)
        env_vars = env_vars_processed

        # Get optional configuration
        muxes = fields.get('muxes')
        if muxes and hasattr(muxes, 'read'):
            muxes = muxes.read().decode()
        elif isinstance(muxes, bytes):
            muxes = muxes.decode()

        usb_mapping = fields.get('usb_mapping')
        if usb_mapping and hasattr(usb_mapping, 'read'):
            usb_mapping = usb_mapping.read().decode()
        elif isinstance(usb_mapping, bytes):
            usb_mapping = usb_mapping.decode()

        dut_commands = fields.get('dut_commands')
        if dut_commands and hasattr(dut_commands, 'read'):
            dut_commands = dut_commands.read().decode()
        elif isinstance(dut_commands, bytes):
            dut_commands = dut_commands.decode()

        # The box-lock holder the CLI acquired with, sent only for a detached
        # run whose lock the CLI freshly took. Its presence is what asks the box
        # to own that lock for the job's lifetime; an older CLI omits it, and a
        # resumed reservation must never send it (see DetachedJobLock).
        lock_holder = get_field_value(fields.get('lock_holder'))
        if isinstance(lock_holder, bytes):
            lock_holder = lock_holder.decode()
        lock_holder = lock_holder or None

        # Open the run record before anything runs. Refusing a request with
        # nothing to run comes first, so a client mistake is not recorded as a
        # run; and on a box whose records are collected, a run the box cannot
        # record is refused rather than run unrecorded.
        PythonExecutor.validate_request(script_file, module_zip)
        lager_process_id, env_vars = resolve_lager_process_id(env_vars)
        try:
            recorder = run_record.RunRecorder.begin(
                lager_process_id,
                script_file=script_file,
                script_name=getattr(self, 'upload_filenames', {}).get('script'),
                module_zip=module_zip,
                args=args,
                timeout_seconds=run_record.effective_timeout(timeout, detach, MAX_TIMEOUT),
                client_field=fields.get(run_record.CLIENT_FIELD),
                runner=runner,
            )
        except run_record.RunRecordUnavailable as e:
            self.send_error_response(503, str(e))
            return
        if recorder is not None:
            env_vars = env_vars + [f'{k}={v}' for k, v in recorder.env.items()]
        # The run's own output folder, named for the id its record is under.
        output_env = run_record.prepare_output_dir(recorder.run_id if recorder else lager_process_id)
        env_vars = env_vars + [f'{k}={v}' for k, v in output_env.items()]

        # Execute
        executor = PythonExecutor()

        if detach:
            # Answer first, work second. parse_multipart has already drained
            # the request body, so nothing is cut off by replying now, and
            # start_detached only validates and registers before handing the
            # job to a thread. Everything slow -- unpacking, pip, the quiesce
            # gate -- happens after the client has been told the job detached,
            # which is what `-d` asked for.
            self.send_json_response(200, executor.start_detached(
                script_file=script_file,
                module_zip=module_zip,
                args=args,
                env_vars=env_vars,
                timeout=timeout,
                stdout_is_stderr=stdout_is_stderr,
                client_ip=self.client_address[0],
                muxes=muxes,
                usb_mapping=usb_mapping,
                dut_commands=dut_commands,
                lock_holder=lock_holder,
                recorder=recorder,
                runner=runner,
            ))
            return

        self.send_streaming_response(executor.execute(
            script_file=script_file,
            module_zip=module_zip,
            args=args,
            env_vars=env_vars,
            detach=False,
            timeout=timeout,
            stdout_is_stderr=stdout_is_stderr,
            client_ip=self.client_address[0],
            muxes=muxes,
            usb_mapping=usb_mapping,
            dut_commands=dut_commands,
            recorder=recorder,
            runner=runner,
        ))

    def _handle_python_kill(self):
        """Handle POST /python/kill - Kill Python process"""
        # An empty body is refused rather than read as {}: a missing
        # lager_process_id means "kill every process".
        data, error = self._json_object_body(empty_ok=False)
        if error:
            return

        sig = data.get('signal', signal.SIGTERM)
        lager_process_id = data.get('lager_process_id')

        PythonExecutor.kill_process(lager_process_id=lager_process_id, sig=sig)
        self.send_json_response(200, {'status': 'killed'})

    def _handle_python_attach(self):
        """Handle POST /python/attach - Reattach to a detached process"""
        import os
        import uuid as uuid_mod
        from lager.exec.process import stream_log_file

        data, error = self._json_object_body()
        if error:
            return

        lager_process_id = data.get('lager_process_id')
        if not lager_process_id:
            self.send_error_response(400, 'lager_process_id is required')
            return

        # Validate UUID format
        try:
            uuid_mod.UUID(lager_process_id)
        except ValueError:
            raise LagerPythonInvalidProcessIdError(lager_process_id)

        # Joined inline rather than through ``process_dir_for``: a containment
        # check is only credited to the function that performs the join, so a
        # shared helper leaves this correct and the analysis blind. See
        # box/lager/util/paths.py. The UUID parse above is the real defence;
        # this states the invariant where it actually holds.
        #
        # The root is read through the module rather than bound at import, so
        # a test that redirects ``executor.PROCESS_REGISTRY_DIR`` at a tmpdir
        # redirects these handlers too -- ``test_python_detach_start.py`` does
        # exactly that. Measured: the check is recognised either way, so there
        # is nothing to trade off here.
        process_dir = os.path.normpath(
            os.path.join(_executor.PROCESS_REGISTRY_DIR, lager_process_id))
        if not process_dir.startswith(_executor.PROCESS_REGISTRY_DIR + os.sep):
            raise LagerPythonInvalidProcessIdError(lager_process_id)
        log_path = os.path.join(process_dir, 'output.log')
        meta_path = os.path.join(process_dir, 'meta.json')

        if not os.path.isdir(process_dir):
            raise LagerPythonProcessNotFoundError(lager_process_id)

        generator = stream_log_file(log_path, meta_path)
        self.send_streaming_response(generator)

    def _handle_python_continue(self):
        """Handle POST /python/continue - Resume a script paused at a breakpoint.

        Writes a `resume` marker into the process dir that the script's
        lager.pause() poll loop is watching for. Returns whether a paused
        breakpoint was present.
        """
        import os
        import uuid as uuid_mod

        try:
            data = self._read_json_body()
        except (json.JSONDecodeError, ValueError):
            self.send_json_response(400, {'error': 'Invalid JSON'})
            return

        lager_process_id = data.get('lager_process_id')
        if not lager_process_id:
            self.send_error_response(400, 'lager_process_id is required')
            return
        try:
            uuid_mod.UUID(lager_process_id)
        except ValueError:
            raise LagerPythonInvalidProcessIdError(lager_process_id)

        # Inline join + containment; see _handle_python_attach.
        process_dir = os.path.normpath(
            os.path.join(_executor.PROCESS_REGISTRY_DIR, lager_process_id))
        if not process_dir.startswith(_executor.PROCESS_REGISTRY_DIR + os.sep):
            raise LagerPythonInvalidProcessIdError(lager_process_id)
        was_paused = os.path.exists(os.path.join(process_dir, 'breakpoint.json'))
        if was_paused:
            with open(os.path.join(process_dir, 'resume'), 'w') as f:
                f.write('1')
        self.send_json_response(200, {'resumed': was_paused})

    def _handle_python_breakpoint(self):
        """Handle POST /python/breakpoint - Report current breakpoint state.

        Returns the breakpoint.json written by lager.pause(), or
        {'paused': False} if the script is not currently paused.
        """
        import os
        import uuid as uuid_mod

        try:
            data = self._read_json_body()
        except (json.JSONDecodeError, ValueError):
            self.send_json_response(400, {'error': 'Invalid JSON'})
            return

        lager_process_id = data.get('lager_process_id')
        if not lager_process_id:
            self.send_error_response(400, 'lager_process_id is required')
            return
        try:
            uuid_mod.UUID(lager_process_id)
        except ValueError:
            raise LagerPythonInvalidProcessIdError(lager_process_id)

        # Inline join + containment; see _handle_python_attach.
        process_dir = os.path.normpath(
            os.path.join(_executor.PROCESS_REGISTRY_DIR, lager_process_id))
        if not process_dir.startswith(_executor.PROCESS_REGISTRY_DIR + os.sep):
            raise LagerPythonInvalidProcessIdError(lager_process_id)
        state_path = os.path.join(process_dir, 'breakpoint.json')
        try:
            with open(state_path, 'r') as f:
                self.send_json_response(200, json.load(f))
        except (OSError, json.JSONDecodeError):
            # OSError covers missing file (FileNotFoundError) plus permission /
            # is-a-directory issues — treat any unreadable state as "not paused".
            self.send_json_response(200, {'paused': False})

    def _handle_test_execute(self):
        """Handle POST /test-execute - Simple test of Python execution"""
        import subprocess
        import tempfile
        from lager.exec.process import make_output_channel, stream_process_output

        logger.info("Handling test-execute request")

        # Create a simple test script
        script_content = b'''
import sys
print("Hello from test script!")
print("Python version:", sys.version)
print("Test execution complete.")
'''

        cleanup_fns = set()
        output_channel = make_output_channel(cleanup_fns)

        # Write script to temp file
        with tempfile.NamedTemporaryFile(delete=False, suffix='.py', mode='wb') as f:
            f.write(script_content)
            script_path = f.name

        # Execute the script
        proc = subprocess.Popen(
            ['/usr/local/bin/python3', script_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,
            bufsize=0,
        )

        self.send_streaming_response(
            stream_process_output(proc, output_channel, cleanup_fns)
        )

    # =========================================================================
    # Custom Binaries Endpoints
    # =========================================================================

    # Paths for customer binaries (canonical values live in lager.binaries.store,
    # shared with the :9000 handlers)
    HOST_BINARIES_DIR = binaries_store.HOST_BINARIES_DIR
    CONTAINER_BINARIES_DIR = binaries_store.CONTAINER_BINARIES_DIR

    def _handle_binaries_list(self):
        """
        Handle GET /binaries/list - List custom binaries on the box

        Returns JSON:
        {
            "binaries": [
                {"name": "my_tool", "size": 12345, "executable": true},
                ...
            ],
            "host_path": "/home/lagerdata/third_party/customer-binaries",
            "mounted": true
        }
        """
        self.send_json_response(200, binaries_store.list_state())

    def _handle_binaries_add(self):
        """
        Handle POST /binaries/add - Upload a binary to the box

        Expects multipart form data:
        - binary: The binary file content
        - name: The name for the binary

        Returns JSON:
        {
            "success": true,
            "name": "my_tool",
            "path": "/home/www-data/customer-binaries/my_tool",
            "restart_required": false
        }
        """
        try:
            fields = self.parse_multipart()
        except Exception as e:
            logger.exception("Failed to parse multipart form data for binaries/add")
            self.send_error_response(400, f"Failed to parse request: {e}")
            return

        # Get the binary file
        binary_file = fields.get('binary')
        if not binary_file:
            self.send_error_response(400, 'binary file is required')
            return

        # Get the name
        name = fields.get('name')
        if name:
            if hasattr(name, 'read'):
                name = name.read()
            if isinstance(name, bytes):
                name = name.decode('utf-8')
        else:
            self.send_error_response(400, 'name is required')
            return

        # Read binary content
        if hasattr(binary_file, 'read'):
            binary_content = binary_file.read()
        elif isinstance(binary_file, bytes):
            binary_content = binary_file
        else:
            self.send_error_response(400, 'Invalid binary file format')
            return

        try:
            result = binaries_store.add_binary(name, binary_content)
        except binaries_store.StoreError as e:
            self.send_error_response(e.status, e.message)
            return
        except Exception as e:
            logger.exception(f"Failed to write binary '{name}'")
            self.send_error_response(500, f"Failed to write binary: {e}")
            return

        logger.info(f"Binary '{name}' uploaded ({len(binary_content)} bytes)")
        self.send_json_response(200, result)

    def _handle_binaries_remove(self):
        """
        Handle POST /binaries/remove - Remove a binary from the box

        Expects JSON body:
        {
            "name": "my_tool"
        }

        Returns JSON:
        {
            "success": true,
            "name": "my_tool"
        }
        """
        data, error = self._json_object_body()
        if error:
            return

        name = data.get('name')

        try:
            result = binaries_store.remove_binary(name)
        except binaries_store.StoreError as e:
            self.send_error_response(e.status, e.message)
            return
        except Exception as e:
            logger.exception(f"Failed to remove binary '{name}'")
            self.send_error_response(500, f"Failed to remove binary: {e}")
            return

        logger.info(f"Binary '{name}' removed")
        self.send_json_response(200, result)


def create_python_service():
    """
    Create and return the Python execution HTTP server.

    Returns:
        ThreadingHTTPServer: Server instance
    """
    server = ThreadingHTTPServer((SERVICE_HOST, SERVICE_PORT), PythonServiceHandler)
    logger.info(f"Python execution service initialized on {SERVICE_HOST}:{SERVICE_PORT}")
    return server


def run_python_service():
    """
    Run the Python execution service (blocking).

    This function starts the HTTP server and runs forever.
    """
    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        handlers=[
            logging.FileHandler('/tmp/lager-python-service.log'),
            logging.StreamHandler()
        ]
    )

    logger.info("Starting Lager Python Execution Service")
    logger.info(f"Listening on {SERVICE_HOST}:{SERVICE_PORT}")

    # Before the first request: a run the last process left open can only be
    # finalized as lost, and doing it now keeps boxSequence free of holes.
    run_record.sweep_lost()

    server = create_python_service()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down Python execution service")
        server.shutdown()


if __name__ == '__main__':
    run_python_service()
