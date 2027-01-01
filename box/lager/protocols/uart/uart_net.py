# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
UART Net class for the lager Python API.

Provides clean access to UART nets from Python scripts running on the box.
"""
from __future__ import annotations

from typing import Optional
import serial


def usb_identity_for_net_record(record: dict) -> Optional[dict]:
    """Best-effort durable USB identity snapshot for a saved uart net record.

    ``pin`` is either a raw ``/dev/tty*`` path (snapshot that node directly)
    or a USB serial number (snapshot the cable's tty matching the record's
    channel/interface). Returns None — never raises — when the device is not
    currently attached, so saving an offline net still succeeds unchanged.
    """
    try:
        from lager.devices import serial_id
        pin = record.get('device_path') or record.get('pin') or ''
        if isinstance(pin, str) and pin.startswith('/dev/'):
            return serial_id.identity_for_tty(pin)
        if pin:
            pin = str(pin)  # tolerate numeric serials stored as JSON numbers
            channel = str(record.get('channel', '0') or '0')
            want = int(channel) if channel.isdigit() else 0
            for cable in serial_id.list_cables():
                if cable.get('serial') == pin:
                    ident = serial_id.identity_for_tty(cable['tty'])
                    if ident and ident.get('interface') in (None, want):
                        return ident
    except Exception:
        pass
    return None


# Pins under here are udev-managed symlinks that re-point at the live node
# after a re-enumeration, so they are resolvable without a usb_identity.
_STABLE_PIN_PREFIX = '/dev/serial/'


def _stable_pin(record: dict) -> str:
    pin = record.get('device_path') or record.get('pin') or ''
    if isinstance(pin, str) and pin.startswith(_STABLE_PIN_PREFIX):
        return pin
    return ''


def has_durable_identity(record: dict) -> bool:
    """True when a uart record can be resolved to its live tty node."""
    return bool(record.get('usb_identity')) or bool(_stable_pin(record))


def live_uart_path(record: dict) -> Optional[str]:
    """Where a saved uart net's device lives right now, or None if absent.

    Mirrors the connect-time resolution order: durable usb_identity first,
    then a stable /dev/serial/by-* symlink. Raw /dev/tty* pins without an
    identity are not resolvable (the stored label is all we know), so callers
    should only attach this for records where has_durable_identity() holds.
    Display-only; never raises.
    """
    try:
        from lager.devices import serial_id
        ident = record.get('usb_identity')
        if ident:
            path = serial_id.resolve_identity(ident)
            if path:
                return path
        pin = _stable_pin(record)
        if pin:
            real = serial_id.resolve_link(pin)
            if real != pin and serial_id.port_exists(real):
                return real
    except Exception:
        pass
    return None


def live_uart_identity(path: str) -> Optional[dict]:
    """The USB device that owns *path* right now, or None. Never raises."""
    try:
        from lager.devices import serial_id
        return serial_id.identity_for_tty(path)
    except Exception:
        return None


def _is_raw_tty(path) -> bool:
    return (isinstance(path, str) and path.startswith('/dev/')
            and not path.startswith(_STABLE_PIN_PREFIX))


def listed_with_live_path(record: dict) -> dict:
    """A listed uart record (already carrying ``live_path``) as clients see it.

    Linux numbers /dev/ttyUSB* and /dev/ttyACM* in the order devices appear,
    so a stored number goes stale after a reboot or a replug, and can then be
    the number of a different port. The Box opens a net by its USB identity,
    so the net still works, but a client that reads the stored path sees the
    wrong port: it shows it, exports it, and takes the wrong port for used.

    So when the net has a USB identity that resolves now, a raw tty path in
    ``pin`` or ``device_path`` is reported as the live one. Left as stored:
    a ``/dev/serial/by-*`` name (udev keeps it true), a pin that is a USB
    serial number, and any net whose device is not attached (``live_path``
    None). Returns a copy when it changes anything; never raises.

    A net saved by a ``/dev/serial/by-*`` name has no USB identity; it gets
    ``live_identity``, the USB device that name is on now, so that
    ``lager nets export`` can name the device in a bench file.
    """
    try:
        live = record.get('live_path')
        if not live:
            return record
        if record.get('usb_identity'):
            stale = {key: live for key in ('pin', 'device_path')
                     if _is_raw_tty(record.get(key)) and record[key] != live}
            return {**record, **stale} if stale else record
        ident = live_uart_identity(live)
        return {**record, 'live_identity': ident} if ident else record
    except Exception:
        return record


class UARTNet:
    """
    Represents a UART net configuration.

    Provides clean API for accessing UART serial ports from Python scripts.

    Example:
        from lager import Net, NetType

        # Get the UART net
        uart_net = Net.get('TARGET_SERIAL', NetType.UART)

        # Get the device path
        device_path = uart_net.get_path()  # Returns "/dev/ttyUSB0"

        # Use with pyserial
        import serial
        ser = serial.Serial(device_path, baudrate=115200)

        # Or use the convenience method
        ser = uart_net.connect(baudrate=115200)
    """

    def __init__(self, name: str, net_config: dict):
        """
        Initialize UART net.

        Args:
            name: Net name
            net_config: Net configuration dict from saved_nets.json
        """
        self.name = name
        self._config = net_config

        # Extract configuration
        self.usb_serial = net_config.get('pin', '')
        self.channel = net_config.get('channel', '0')
        self.params = net_config.get('params', {})

        # Cache the device path (lazy loaded)
        self._device_path: Optional[str] = None
        self._console = None
        # Pause lease on the box's console capture of this net, taken by the
        # first raw access to the port (get_path/connect). See _yield_console.
        self._console_lease: Optional[str] = None

    @property
    def console(self):
        """This net's console capture: read it, wait on it, write to it.

        Many readers (scripts, ``lager console`` users) share one capture,
        so reading never takes the port from anyone. The first access starts
        the capture if it is not running.

        Example:
            con = Net.get('DUT_UART', NetType.UART).console
            con.send('version')
            print(con.expect(r'v(\\d+\\.\\d+)', timeout=5).group(1))
            recent = con.lines(since=-10)      # the last 10 seconds

        Returns a :class:`lager.protocols.uart.console_client.Console`.
        """
        if self._console is None:
            from .console_client import Console
            self._console = Console(self.name)
        return self._console

    def _yield_console(self, device_path: Optional[str] = None) -> None:
        """Ask the box's console capture of this net, if one runs, to let go
        of the port before this script opens it directly.

        The capture comes back when this process exits (or when the
        connection from :meth:`connect` is closed). With no capture running
        this is one fast local request and changes nothing.
        """
        if self._console_lease is not None:
            return
        from .console_client import pause_capture
        self._console_lease = pause_capture(
            self.name, device_path=device_path,
            reason=f'script pid {__import__("os").getpid()} opened the port')

    def _release_console(self) -> None:
        if self._console_lease is None:
            return
        from .console_client import resume_capture
        lease, self._console_lease = self._console_lease, None
        resume_capture(self.name, lease)

    def get_path(self) -> str:
        """
        Get the device path for this UART net.

        Returns:
            Device path like "/dev/ttyUSB0"

        Raises:
            FileNotFoundError: If the UART device is not connected
        """
        from lager.devices import serial_id

        if self._device_path is not None and not serial_id.port_exists(self._device_path):
            # The cached node vanished (USB re-enumeration); re-resolve.
            self._device_path = None

        if self._device_path is None:
            # Use the dispatcher to resolve the device path
            from .uart_bridge import UARTBridge

            # Create a temporary bridge instance just to get the device path
            # The bridge __init__ resolves the USB serial to a /dev path
            bridge = UARTBridge(
                bridge_serial=self.usb_serial,
                port=self.channel,
                device_path=self._config.get('device_path'),
                usb_identity=self._config.get('usb_identity'),
                baudrate=self.params.get('baudrate', 115200)
            )
            self._device_path = bridge.device_path

        # A caller that wants the path is about to open it: a console capture
        # of this net lets go of the port until this process exits.
        self._yield_console(self._device_path)
        return self._device_path

    def connect(self, **overrides) -> serial.Serial:
        """
        Connect to the UART serial port with pyserial.

        Args:
            **overrides: Parameter overrides (baudrate, bytesize, parity, stopbits, etc.)

        Returns:
            Connected pyserial Serial object

        Example:
            ser = uart_net.connect(baudrate=115200, timeout=1.0)
            data = ser.read(100)
            ser.write(b"hello\\n")
        """
        from .uart_bridge import UARTBridge

        # Merge params with overrides
        final_params = {**self.params, **overrides}

        # Create bridge driver
        bridge = UARTBridge(
            bridge_serial=self.usb_serial,
            port=self.channel,
            device_path=self._config.get('device_path'),
            usb_identity=self._config.get('usb_identity'),
            **final_params
        )

        # A console capture of this net (``lager console``) lets go of the
        # port first; closing the returned connection gives it back.
        self._yield_console(bridge.device_path)

        # Connect and return the serial connection
        try:
            bridge._connect()
        except Exception:
            self._release_console()
            raise
        conn = bridge.serial_conn
        real_close = conn.close

        def close():
            try:
                real_close()
            finally:
                self._release_console()

        # Instance attribute: Serial.__exit__ and every caller of close() get
        # this one, and the object stays a real serial.Serial.
        conn.close = close
        return conn

    def get_baudrate(self) -> int:
        """Get the configured baudrate for this net."""
        return self.params.get('baudrate', 115200)

    def get_config(self) -> dict:
        """Get the raw net configuration dict."""
        return self._config.copy()

    def __str__(self):
        return f'<UARTNet name="{self.name}" path="{self._device_path or "not connected"}">'

    def __repr__(self):
        return str(self)
