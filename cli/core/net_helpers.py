# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Consolidated helper functions for net-based CLI commands.

This module provides common functionality for commands that work with nets,
eliminating code duplication across supply, battery, solar, eload, scope,
logic, thermocouple, watt, and other net-based command modules.

Usage:
    from cli.core.net_helpers import (
        require_netname,
        resolve_box,
        run_net_py,
        list_nets_by_role,
        validate_net,
        display_nets,
        display_nets_table,
        run_backend,
    )

Example:
    @my_command.command()
    @click.pass_context
    @click.option("--box", required=False)
    def start(ctx, box):
        box_ip = resolve_box(ctx, box)
        netname = require_netname(ctx, "scope")
        run_backend(ctx, box_ip, "scope.py", "start_capture", netname=netname)
"""
from __future__ import annotations

import json
import math
import re
from typing import TYPE_CHECKING, NoReturn

import click
from texttable import Texttable

from .. import exit_codes
from .param_types import require_finite

if TYPE_CHECKING:
    from typing import Any, Callable


# =============================================================================
# Box Resolution
# =============================================================================

def resolve_box(ctx: click.Context, box: str | None, *, read_only: bool = False) -> str:
    """
    Resolve box name to IP address if it's a local box.

    This function handles the common pattern of resolving a box name or IP
    address to a validated box IP. It uses the box_storage module to look up
    local box configurations.

    Args:
        ctx: Click context object
        box: Box name (from local config) or IP address, or None for default

    Returns:
        Resolved and validated box IP address

    Raises:
        click.UsageError: If box cannot be resolved

    A read-only caller (``read_only=True``) is not refused by another
    holder's lock; it gets a one-line note instead. Pass it only for commands
    that write nothing to the box or its instruments and take no device lock.

    Example:
        box_ip = resolve_box(ctx, box)
    """
    from ..box_storage import resolve_and_validate_box
    return resolve_and_validate_box(ctx, box, read_only=read_only)


def group_box(ctx: click.Context, box: str | None) -> str | None:
    """The box a subcommand targets: its own ``--box``, else its group's.

    A net group such as ``lager supply --box B NET enable`` takes ``--box``
    before the net name, but the subcommand reads only its own ``--box``.
    Without this fallback the group's box served the net listing alone and
    the subcommand acted on the default box. The nearest enclosing group
    that was given a ``--box`` wins, so a nested group (``lager scope --box B
    NET measure vpp``) reaches it too. None still means the default box.
    """
    if box is not None:
        return box
    parent = ctx.parent
    while parent is not None:
        value = parent.params.get("box")
        if value is not None:
            return value
        parent = parent.parent
    return None


def is_read_call(ctx: click.Context) -> bool:
    """Whether the command ``ctx`` runs only reads, by its safety class.

    Uses the parsed parameters, so ``supply voltage NET`` (no value) is a read
    and ``supply voltage NET 3.3`` is not. A command the table does not know
    is not a read.
    """
    from ..agent.read_only import command_path
    from ..agent.safety import READ, classify_call
    path = command_path(ctx)
    if not path:
        return False
    return classify_call(path, ctx.params or {}) == READ


def resolve_box_locked(
    ctx: click.Context,
    box: str | None,
    command_name: str,
    *,
    hold: bool = False,
) -> str:
    """Resolve box IP *and* acquire an ephemeral auto-lock for this command.

    Behaves identically to :func:`resolve_box` but additionally acquires a
    short-lived (TTL-based, heartbeat-refreshed) lock for the duration of the
    CLI process. The lock is released on normal exit, exception, or signal.

    If the box is already locked by the same user (e.g. via ``lager boxes
    lock``), the pre-existing lock is preserved and no release is registered.

    A call that only reads (its safety class, see :func:`is_read_call`) takes
    no lock. It checks the lock instead: another holder's lock refuses it with
    exit 6, as before, and a box that does not accept the connection ends it
    with exit 4. So a read never makes the box look busy to someone else.
    ``hold=True`` takes the lock for a read too: use it for a read that keeps
    an instrument busy for a long time (a sniffer capture), so that nobody
    locks the box and starts a run in the middle of it.

    Args:
        ctx: Click context object.
        box: Box name or IP, or None for the default box.
        command_name: Human-readable command name for heartbeat warnings
            (e.g. ``'gpi'``, ``'debug flash'``).
        hold: Take the lock even when the call only reads.

    Returns:
        Resolved and validated box IP address.
    """
    from ..box_storage import (
        resolve_and_validate_box_with_name,
        auto_lock_acquire_for_command,
    )
    import os

    if os.getenv('LAGER_AUTO_LOCK_DISABLE'):
        return resolve_and_validate_box_with_name(ctx, box)[0]
    if not hold and is_read_call(ctx):
        return resolve_and_validate_box_with_name(
            ctx, box, unreachable_exits=True)[0]

    ip, box_name = resolve_and_validate_box_with_name(ctx, box)

    # A net command needs the box, so a box that will not accept a
    # connection ends it here (exit 4) instead of after the net list and
    # the command's own request have each timed out.
    release = auto_lock_acquire_for_command(
        ip, box_name or ip, command_name, unreachable_exits=True,
    )
    # Stash the release callable on the Click context so downstream code
    # (or test fixtures) can access it if needed. The atexit hook inside
    # auto_lock_acquire_for_command handles process-death paths.
    if not hasattr(ctx, 'obj') or ctx.obj is None:
        ctx.ensure_object(dict)
    if isinstance(ctx.obj, dict):
        ctx.obj.setdefault('_lock_releases', []).append(release)
    else:
        existing = getattr(ctx.obj, '_lock_releases', None)
        if existing is None:
            ctx.obj._lock_releases = []
        ctx.obj._lock_releases.append(release)

    return ip


# =============================================================================
# Netname Handling
# =============================================================================

def require_netname(ctx: click.Context, command_name: str) -> str:
    """
    Get the netname from context, raising a UsageError if not set.

    This function implements the common pattern of requiring a net name
    argument for commands that operate on specific nets.

    Args:
        ctx: Click context object (must have ctx.obj.netname set by group)
        command_name: Name of the command for error message (e.g., "supply", "scope")

    Returns:
        The netname string

    Raises:
        click.UsageError: If netname is not set in context

    Example:
        @supply.command()
        @click.pass_context
        def voltage(ctx, box):
            netname = require_netname(ctx, "supply")
            # netname is now guaranteed to be a non-empty string
    """
    netname = getattr(ctx.obj, "netname", None)
    if not netname:
        raise click.UsageError(
            f"NET_NAME required.\n\n"
            f"Usage: lager {command_name} [NET_NAME] [COMMAND] --box [BOX_NAME]\n"
            f"Example: lager {command_name} {command_name}1 disable"
        )
    return netname


def get_netname_or_none(ctx: click.Context) -> str | None:
    """
    Get the netname from context, returning None if not set.

    Unlike require_netname(), this function does not raise an error
    if netname is not set. Useful for commands that can operate
    without a specific net (e.g., listing all nets).

    Args:
        ctx: Click context object

    Returns:
        The netname string if set, None otherwise
    """
    return getattr(ctx.obj, "netname", None)


# =============================================================================
# Output formatting
# =============================================================================

def fmt_si(value: float, unit: str) -> str:
    """Format a value with an appropriate SI prefix (mirrors the box-side
    ``lager.measurement.format_utils.fmt_si`` so CLI output matches what the
    old on-box impl scripts printed).

    Scales sub-unit magnitudes into milli/micro/nano so small readings stay
    readable (e.g. ``52.340 µW`` instead of ``0.000 W``); falls back to
    scientific notation when even nano would round to zero.
    """
    abs_val = abs(value)
    if abs_val == 0.0:
        return f"{value:.3f} {unit}"
    if abs_val >= 1.0:
        scaled, prefix = value, ""
    elif abs_val >= 1e-3:
        scaled, prefix = value * 1e3, "m"
    elif abs_val >= 1e-6:
        scaled, prefix = value * 1e6, "µ"
    else:
        scaled, prefix = value * 1e9, "n"
    if abs(scaled) < 0.0005:
        return f"{value:.3e} {unit}"
    return f"{scaled:.3f} {prefix}{unit}"


# =============================================================================
# Net Operations (querying box for nets)
# =============================================================================

# Box HTTP API port (box_http_server.py). All net data plane traffic goes here
# instead of the legacy :5000 `lager python` script-upload path.
NET_HTTP_PORT = 9000

# Shared timeout for the quick net metadata/command round-trips.
_NET_HTTP_TIMEOUT = 10


def box_command_error(result, status_code, endpoint, fallback) -> str:
    """Build the user-facing error for a failed :9000 command response.

    The "update the box" hint is gated on the SHAPE of the body, not on the
    status code. Every :9000 command handler sets ``success`` in its own JSON,
    including its 404s — and a handler's 404 means the net or its instrument
    was not found, which an update cannot fix. Only Flask's built-in 404, which
    carries no ``success`` key, means this box image predates the endpoint.

    Keying the hint on the code alone told people to update the box whenever an
    instrument was unplugged: an absent USB hub reported "device-not-found: No
    Acroname hub detected on USB with serial 0x… . This box image does not
    expose /usb/command; update the box." Both halves cannot be true, and the
    second one sends the diagnosis somewhere the fault never was.
    """
    body = result if isinstance(result, dict) else {}
    error = body.get('error') or fallback
    if status_code == 404 and 'success' not in body:
        error = f"{error}. This box image does not expose {endpoint}; update the box."
    return error


def echo_box_request_failure(box_ip: str, exc, timeout=None) -> None:
    """Print the right diagnosis for a failed box HTTP call.

    A read timeout means the box accepted the request but the operation
    outran its budget (first contact with an instrument can take a while)
    — telling the user to check their network sends them down the wrong
    path, and the operation may still complete on the box. Anything else
    (connection refused/reset, connect timeout) is a genuine
    can't-reach-the-box condition.
    """
    problem, _ = box_request_failure(box_ip, exc, timeout=timeout)
    click.secho(f"Error: {problem}", fg="red", err=True)


def box_request_failure(box_ip: str, exc, timeout=None) -> tuple[str, int]:
    """The diagnosis :func:`echo_box_request_failure` prints, and its exit code.

    A read timeout exits ``TIMEOUT`` (5); anything else is ``UNREACHABLE`` (4).
    """
    import requests

    if isinstance(exc, requests.ReadTimeout):
        after = f" within {timeout:g}s" if timeout else ""
        return (
            f"the box at {box_ip}:{NET_HTTP_PORT} accepted the request "
            f"but did not answer{after}. The operation can be slow and can still "
            f"complete on the box; try again in a moment.",
            exit_codes.TIMEOUT,
        )
    return (
        f"cannot reach box at {box_ip}:{NET_HTTP_PORT}. "
        f"Check network/Tailscale and that the box is online and updated.",
        exit_codes.UNREACHABLE,
    )


# What instrument drivers say when the device is not there: LabJack's
# LJME_DEVICE_NOT_FOUND, the USB hub's "device-not-found", and the plain forms.
_MISSING_DEVICE = re.compile(
    r"DEVICE_NOT_FOUND|device[- ]not[- ]found|no such device|device not found|"
    r"not found on USB|no device (?:was )?found|ENODEV",
    re.IGNORECASE)


def _names_a_missing_device(error: str) -> bool:
    """Whether a box error says the instrument itself is missing."""
    return bool(_MISSING_DEVICE.search(error))


#: How a failed ``/net/command`` HTTP status maps to an exit code (see
#: cli.exit_codes). The box sends 404 for an unknown net, 400 for a bad value
#: or action, 501 for a role its image does not serve, and 504 when a custom
#: driver timed out. Anything else (502 hardware error, 500, 409 busy, 503
#: driver unavailable) is a plain failure.
_NET_COMMAND_STATUS_EXIT = {
    404: exit_codes.NOT_FOUND,
    400: exit_codes.USAGE,
    501: exit_codes.NOT_SUPPORTED,
    504: exit_codes.TIMEOUT,
}


def bench_fault_details(status_code: int, result: dict) -> dict | None:
    """The facts of a bench fault in a failed box reply, or None.

    A box that knows about bench faults puts a ``fault`` object on the 502s
    of ``/net/command``, ``/supply/command``, ``/battery/command`` and
    ``/usb/command`` (``box/lager/http_handlers/bench_fault.py``), with
    ``bench_fault`` true for an instrument that failed and false for a 502
    that is not the bench's failure, such as a safety-limit refusal.

    A reply without one, from an older box, is not read as a bench fault: its
    text cannot tell an instrument failure from a safety refusal, which must
    stay exit 1. ``status_code`` is unused for that reason; it is kept so a
    caller passes what it has.

    The dict holds what the box named, from ``net``, ``role``,
    ``instrument`` and ``address``, and goes in the error envelope's
    ``details``.
    """
    del status_code
    fault = result.get("fault") if isinstance(result, dict) else None
    if not isinstance(fault, dict) or fault.get("bench_fault") is not True:
        return None
    return {key: fault[key] for key in ("net", "role", "instrument", "address")
            if fault.get(key) is not None}


def die_bench_fault(problem: str, details: dict, *, netname: str | None = None,
                    box: str | None = None) -> NoReturn:
    """End the command with exit 12 (``bench_fault``), naming the instrument."""
    from ..errors import die

    net = details.get("net") or netname
    instrument = details.get("instrument")
    what = f"The instrument {instrument}" if instrument else "The instrument"
    where = f" on net {net}" if net else ""
    fixes = []
    if box:
        fixes = [f"lager instruments --box {box}", f"lager hello --box {box}"]
    full = dict(details)
    if net and "net" not in full:
        full["net"] = net
    die(problem,
        cause=f"{what}{where} failed. This is a bench fault, not a firmware failure.",
        fixes=fixes, exit_code=exit_codes.BENCH_FAULT, details=full)


# Boxes we've already warned about being unreachable during a net listing;
# once per CLI process so repeated fetch_nets calls (e.g. the TUI) don't spam.
_fetch_nets_unreachable_warned: set[str] = set()


def fetch_nets_checked(box_ip: str) -> tuple[list[dict], bool]:
    """Fetch saved nets and report whether the box was reachable.

    Same as :func:`fetch_nets`, but returns ``(nets, reachable)``. Callers that
    turn an empty listing into a user-facing verdict need the second value:
    "no nets configured" and "could not reach the box" both arrive here as [],
    and telling someone to create a net that already exists sends the diagnosis
    somewhere the fault never was.
    """
    import requests
    from ..gateway_auth import auth_headers_for_box
    from ..box_storage import _check_gateway

    base = f"http://{box_ip}:{NET_HTTP_PORT}"
    auth = auth_headers_for_box(box_ip)
    connect_failures = 0
    try:
        resp = requests.get(f"{base}/nets/list", timeout=_NET_HTTP_TIMEOUT, headers=auth)
        resp = _check_gateway(resp, box_ip)
        if resp.status_code == 200:
            data = resp.json()
            # /nets/list returns a bare array; tolerate the {"nets": [...]} shape.
            if isinstance(data, dict):
                data = data.get("nets", [])
            if isinstance(data, list):
                return data, True
    except (requests.ConnectionError, requests.Timeout):
        connect_failures += 1
    except (requests.RequestException, ValueError):
        pass

    # Older boxes: /uart/nets/list returns {"nets": [...]}.
    try:
        resp = requests.get(f"{base}/uart/nets/list", timeout=_NET_HTTP_TIMEOUT, headers=auth)
        resp = _check_gateway(resp, box_ip)
        if resp.status_code == 200:
            data = resp.json()
            nets = data.get("nets", []) if isinstance(data, dict) else data
            if isinstance(nets, list):
                return nets, True
    except (requests.ConnectionError, requests.Timeout):
        connect_failures += 1
    except (requests.RequestException, ValueError):
        pass

    if connect_failures == 2 and box_ip not in _fetch_nets_unreachable_warned:
        _fetch_nets_unreachable_warned.add(box_ip)
        from ..output import warn
        warn(
            f"Warning: the box at {box_ip}:{NET_HTTP_PORT} did not answer the "
            f"net list — treating as no nets. Check network/Tailscale and that the "
            f"box is online and updated.",
            fixes=[f"lager hello --box {box_ip}"],
        )

    return [], connect_failures < 2



def fetch_nets(box_ip: str) -> list[dict]:
    """Fetch all saved nets from the box over HTTP (:9000/nets/list).

    Returns the raw saved-net records (name/role/instrument/pin/address/params).
    This replaces the old `net.py list` exec on :5000 — listing is now a plain
    read against the long-lived box HTTP server.

    Falls back to the older `/uart/nets/list` shape ({"nets": [...]}) so the CLI
    keeps listing on box images that predate `/nets/list`.

    Returns [] when the box has no nets — and also when it is unreachable, so
    callers can keep treating the result uniformly. To stop connectivity
    problems masquerading as "no nets configured", the unreachable case prints
    a stderr warning (once per box per process) before returning [].
    """
    return fetch_nets_checked(box_ip)[0]


def post_net_command(
    ctx: click.Context,
    box_addr: str,
    netname: str,
    action: str,
    role: str | None = None,
    quiet: bool = False,
    http_timeout: float | None = _NET_HTTP_TIMEOUT,
    unknown_means_old_box: bool = False,
    **params: Any,
) -> dict:
    """Drive a net via the box's warm HTTP endpoint (POST :9000/net/command).

    This is the 9000-only replacement for the per-call `lager python` exec path:
    the box resolves the net's role from saved_nets.json and dispatches to an
    in-process driver, so there is no subprocess spawn / `import lager` per call
    and no Python script uploaded to the box.

    On success, prints ``result['message']`` (unless ``quiet``) and returns the
    parsed JSON dict. On any failure it prints a clear error and raises
    ``SystemExit(1)`` — there is intentionally no :5000 fallback.

    Args:
        ctx: Click context (unused today; kept for a uniform call signature).
        box_addr: Resolved box IP address. (Named box_addr so callers can
            forward a ``box_ip`` **param to the box, e.g. the webcam viewer URL.)
        netname: Target net name.
        action: Role-specific action (e.g. "input", "read", "voltage").
        role: Optional role hint; the box verifies it against saved_nets.json.
        quiet: If True, do not echo the success message (caller formats output).
        http_timeout: HTTP client timeout in seconds. Defaults to the
            quick-command budget; callers whose action blocks on the box for a
            caller-controlled duration (energy/watt integration windows,
            gpi --wait-for) MUST widen this past that duration or the client
            aborts a healthy request with ReadTimeout. None disables the client
            timeout. (Named ``http_timeout`` because ``timeout`` is a valid
            action param, e.g. gpio wait_for_level.)
        unknown_means_old_box: If True, a box that does not know ``action``
            is reported as too old for the command (exit NOT_SUPPORTED, with
            the update to run) and not as a usage error. Only for an action
            name the CLI itself chose: where the user types the action, as
            for a custom driver, an unknown one is their mistake.
        **params: Action parameters forwarded verbatim under ``params``.

    Returns:
        The parsed response dict (includes ``message`` and optional ``value``).
    """
    import requests

    payload: dict[str, Any] = {"netname": netname, "action": action, "params": params}
    if role is not None:
        payload["role"] = role

    from ..gateway_auth import auth_headers_for_box
    from ..box_storage import _check_gateway

    from ..errors import die

    # Every failure below goes through die(): styled "Error: ..." on a
    # terminal, the one-line JSON envelope in JSON output mode, and an exit
    # code that names the failure. die() raises SystemExit, which no caller's
    # broad `except Exception` swallows.
    url = f"http://{box_addr}:{NET_HTTP_PORT}/net/command"
    try:
        resp = requests.post(url, json=payload, timeout=http_timeout,
                             headers=auth_headers_for_box(box_addr))
        resp = _check_gateway(resp, box_addr)
    except (requests.ConnectionError, requests.Timeout) as e:
        problem, code = box_request_failure(box_addr, e, timeout=http_timeout)
        die(problem, exit_code=code)
    except requests.RequestException as e:
        die(f"request to box failed: {e}", exit_code=exit_codes.UNREACHABLE)

    try:
        result = resp.json()
    except ValueError:
        die(f"box returned a non-JSON response (HTTP {resp.status_code}).")
    if not isinstance(result, dict):
        die(f"box returned an unexpected response (HTTP {resp.status_code}).")

    if resp.status_code == 200 and result.get("success"):
        # Outside the `quiet` guard on purpose. Callers that format their own
        # output pass quiet=True -- `lager spi`, `lager dac`, `lager gpi` --
        # and those are exactly the commands a clamped clock or a refused
        # setting matters to. A box that sends no warnings adds no output.
        from ..output import errors_as_json, warn
        for note in result.get("warnings") or []:
            warn(f"[WARNING] {note}")
        if not quiet:
            message = result.get("message", "Command executed")
            if errors_as_json():
                # JSON mode: the box's whole result, one object on stdout,
                # for every command that leaves its output to this helper.
                out = {"netname": netname, "action": action}
                out.update({k: v for k, v in result.items()
                            if k not in ("success", "warnings")})
                out.setdefault("message", message)
                click.echo(json.dumps(out, default=str))
            else:
                click.echo(f"[OK] {message}")
        return result

    error = result.get("error") or f"HTTP {resp.status_code}"
    code = _NET_COMMAND_STATUS_EXIT.get(resp.status_code, exit_codes.FAILURE)
    if resp.status_code in (500, 502, 503) and _names_a_missing_device(str(error)):
        # The box reports an instrument that is gone (unplugged, off, not
        # enumerated) as a generic hardware error; an agent needs to tell it
        # from other failures, so it is NOT_FOUND with the commands to check.
        die(str(error), exit_code=exit_codes.NOT_FOUND,
            cause="The instrument of this net is not on the box's USB bus, or does not answer.",
            fixes=[f"lager instruments --box {box_addr}", f"lager nets --box {box_addr}"])
    from ..agent.policy import die_if_refused
    die_if_refused(result)
    fault = bench_fault_details(resp.status_code, result)
    if fault is not None:
        die_bench_fault(str(error), fault, netname=netname, box=box_addr)
    if (unknown_means_old_box and resp.status_code == 400
            and str(error).startswith(f"Unknown action '{action}' for ")):
        die(
            f"this box does not have the '{action}' command for this net. "
            f"It runs an older lager version than this CLI.",
            exit_code=exit_codes.NOT_SUPPORTED,
            fixes=[f"lager update --box {box_addr}"],
        )
    if resp.status_code == 501:
        die(
            f"{error}. This box image does not support the "
            f"'/net/command' path for this net; update the box.",
            exit_code=code,
            fixes=[f"lager update --box {box_addr}"],
        )
    die(str(error), exit_code=code)


# The box host has no BlueZ, so bleak's D-Bus call for org.bluez fails. A box
# on a current image already sends this text (box/lager/http_handlers/ble.py
# BLUEZ_UNAVAILABLE_MESSAGE; a unit test pins the two); an older image sends the
# raw D-Bus error, which is rewritten here so it reads the same.
BLUEZ_UNAVAILABLE_MESSAGE = (
    "BlueZ is not running on the box host. Run `lager update` for this box, "
    "or on the box run: sudo apt install -y bluez && sudo systemctl enable --now bluetooth"
)


def _box_error_text(error: Any) -> str:
    text = str(error)
    if "org.bluez" in text and "ServiceUnknown" in text:
        return BLUEZ_UNAVAILABLE_MESSAGE
    return text


def post_box_command(
    ctx: click.Context,
    box_ip: str,
    endpoint: str,
    action: str,
    quiet: bool = False,
    http_timeout: float | None = _NET_HTTP_TIMEOUT,
    **params: Any,
) -> dict:
    """Drive a box-level (non-net) capability endpoint on port 9000.

    Same contract as :func:`post_net_command`, but for capabilities that are
    a property of the box itself rather than a saved net — the box's own
    Bluetooth adapter (``/ble/command``, ``/blufi/command``) and wlan
    interface (``/wifi/command``). No ``netname`` is sent.

    Args:
        ctx: Click context (unused today; kept for a uniform call signature).
        box_ip: Resolved box IP address.
        endpoint: Endpoint path, e.g. "/ble/command".
        action: Endpoint-specific action (e.g. "scan", "provision").
        quiet: If True, do not echo the success message (caller formats output).
        http_timeout: HTTP client timeout in seconds. Callers whose action
            blocks on the box for a caller-controlled duration (BLE scan
            timeout, blufi provisioning) MUST widen this past that duration.
        **params: Action parameters forwarded verbatim under ``params``.

    Returns:
        The parsed response dict (includes ``message`` and optional ``value``).
    """
    import requests
    from ..gateway_auth import auth_headers_for_box
    from ..box_storage import _check_gateway

    from ..errors import die

    # Every failure goes through die(), as in post_net_command.
    payload: dict[str, Any] = {"action": action, "params": params}
    url = f"http://{box_ip}:{NET_HTTP_PORT}{endpoint}"
    try:
        resp = requests.post(url, json=payload, timeout=http_timeout,
                             headers=auth_headers_for_box(box_ip))
        resp = _check_gateway(resp, box_ip)
    except (requests.ConnectionError, requests.Timeout) as e:
        problem, code = box_request_failure(box_ip, e, timeout=http_timeout)
        die(problem, exit_code=code)
    except requests.RequestException as e:
        die(f"request to box failed: {e}", exit_code=exit_codes.UNREACHABLE)

    try:
        result = resp.json()
    except ValueError:
        die(f"box returned a non-JSON response (HTTP {resp.status_code}).")
    if not isinstance(result, dict):
        die(f"box returned an unexpected response (HTTP {resp.status_code}).")

    if resp.status_code == 200 and result.get("success"):
        # Outside the `quiet` guard on purpose. Callers that format their own
        # output pass quiet=True -- `lager spi`, `lager dac`, `lager gpi` --
        # and those are exactly the commands a clamped clock or a refused
        # setting matters to. A box that sends no warnings adds no output.
        from ..output import errors_as_json, warn
        for note in result.get("warnings") or []:
            warn(f"[WARNING] {note}")
        if not quiet:
            message = result.get("message", "Command executed")
            if errors_as_json():
                # JSON mode: the box's whole result, one object on stdout,
                # for every command that leaves its output to this helper.
                out = {"action": action}
                out.update({k: v for k, v in result.items()
                            if k not in ("success", "warnings")})
                out.setdefault("message", message)
                click.echo(json.dumps(out, default=str))
            else:
                click.echo(f"[OK] {message}")
        return result

    error = result.get("error") or f"HTTP {resp.status_code}"
    if resp.status_code == 404 and "does not exist" in str(error):
        die(f"this box image does not serve {endpoint}; update the box.",
            exit_code=exit_codes.NOT_SUPPORTED,
            fixes=[f"lager update --box {box_ip}"])
    die(_box_error_text(error),
        exit_code=_NET_COMMAND_STATUS_EXIT.get(resp.status_code, exit_codes.FAILURE))


def run_net_py(ctx: click.Context, box: str, *args: str) -> list[dict]:
    """Return saved nets for the box (compatibility shim over :9000/nets/list).

    Historically this ran ``net.py list`` on :5000 and parsed stdout. It is now
    a thin wrapper over :func:`fetch_nets` so every net listing/validation path
    uses the warm HTTP API. Only the ``list`` form is used by callers.

    Args:
        ctx: Click context object (unused; kept for signature compatibility).
        box: Box IP address.
        *args: Legacy args; ignored (listing is the only supported form).

    Returns:
        List of net dictionaries. Returns [] if the box is unreachable.
    """
    return fetch_nets(box)


def list_nets_by_role(ctx: click.Context, box: str, role: str | tuple[str, ...]) -> list[dict]:
    """
    List all nets with the specified role.

    This function filters the nets returned by run_net_py() to only
    include nets matching the specified role.

    Args:
        ctx: Click context object
        box: Box IP address
        role: Net role to filter by (e.g., "power-supply", "battery", "scope"),
            or a tuple of roles, any of which matches

    Returns:
        List of net dictionaries matching the specified role

    Example:
        supply_nets = list_nets_by_role(ctx, box_ip, "power-supply")
        battery_nets = list_nets_by_role(ctx, box_ip, "battery")
    """
    roles = (role,) if isinstance(role, str) else tuple(role)
    recs = run_net_py(ctx, box, "list")
    return [r for r in recs if r.get("role") in roles]


def validate_net(ctx: click.Context, box: str, netname: str, net_role: str) -> bool:
    """
    Validate that a net exists and has the specified role.

    This function checks if a named net exists on the box and has
    the expected role. Useful for validating user input before
    executing commands.

    Args:
        ctx: Click context object
        box: Box IP address
        netname: Name of the net to validate
        net_role: Expected role of the net

    Returns:
        True if net exists with the specified role, False otherwise

    Example:
        if not validate_net(ctx, box_ip, netname, "power-supply"):
            click.echo(f"{netname} is not a power supply net")
            return
    """
    nets = run_net_py(ctx, box, "list")
    for net in nets:
        if net.get("name") == netname and net.get("role") == net_role:
            return True
    return False


def find_net_by_name(ctx: click.Context, box: str, netname: str) -> dict | None:
    """
    Find a net by name and return its full record.

    Args:
        ctx: Click context object
        box: Box IP address
        netname: Name of the net to find

    Returns:
        Net dictionary if found, None otherwise

    Example:
        net = find_net_by_name(ctx, box_ip, "supply1")
        if net:
            print(f"Instrument: {net.get('instrument')}")
    """
    nets = run_net_py(ctx, box, "list")
    for net in nets:
        if net.get("name") == netname:
            return net
    return None


# =============================================================================
# Display Functions
# =============================================================================

def emit_nets_json(nets: list[dict]) -> bool:
    """In JSON output mode, print ``{"nets": [...]}`` and return True.

    A net listing is a table in text mode. A caller that parses JSON gets the
    records instead, an empty list when there are none. Returns False in text
    mode, and prints nothing.
    """
    from ..output import echo_json, emit, errors_as_json
    if not errors_as_json():
        return False
    echo_json({"nets": list(nets or [])})
    return True


def display_nets(
    ctx: click.Context,
    box: str,
    netname: str | None,
    role: str | tuple[str, ...],
    role_label: str,
) -> None:
    """
    Display nets of a specific role in a formatted table.

    This function fetches nets matching the specified role and displays
    them in a formatted ASCII table using texttable.

    Args:
        ctx: Click context object
        box: Box IP address
        netname: Optional specific net name to display, or None for all
        role: Net role to filter by (e.g., "power-supply", "battery"), or a
            tuple of roles to list together (the scope and its channels)
        role_label: Human-readable label for the role (e.g., "power supply", "battery")

    Example:
        # Display all power supply nets
        display_nets(ctx, box_ip, None, "power-supply", "power supply")

        # Display a specific net
        display_nets(ctx, box_ip, "supply1", "power-supply", "power supply")

    In JSON output mode it prints ``{"nets": [...]}`` instead: the box's own
    records, the shape ``lager nets --json`` uses.
    """
    nets = list_nets_by_role(ctx, box, role)
    if emit_nets_json([rec for rec in nets
                       if netname is None or netname == rec.get("name")]):
        return
    if not nets:
        click.echo(f"No {role_label} nets found on this box.")
        return

    table = Texttable()
    table.set_deco(Texttable.HEADER)
    table.set_cols_dtype(["t", "t", "t", "t", "t"])
    table.set_cols_align(["l", "l", "l", "l", "l"])
    table.header(["Name", "Net Type", "Instrument", "Channel", "Address"])

    for rec in nets:
        if netname is None or netname == rec.get("name"):
            table.add_row([
                rec.get("name", ""),
                rec.get("role", ""),
                rec.get("instrument", ""),
                rec.get("pin", ""),
                rec.get("address", "")
            ])

    click.echo(table.draw())


def display_nets_table(
    nets: list[dict],
    headers: list[str] | None = None,
    empty_message: str = "No nets to display.",
) -> None:
    """
    Display a list of net records in a formatted table.

    This is a simpler alternative to display_nets() that takes pre-fetched
    net records directly, useful when you've already filtered/processed the data.

    Args:
        nets: List of net dictionaries with keys: name, role, instrument, pin, address
        headers: Optional list of column headers (default: standard net columns)
        empty_message: Message to show if nets list is empty

    Example:
        nets = list_nets_by_role(ctx, box, "power-supply")
        display_nets_table(nets, empty_message="No power supplies configured")

    In JSON output mode it prints ``{"nets": [...]}`` instead.
    """
    if emit_nets_json(nets):
        return
    if not nets:
        click.echo(empty_message)
        return

    if headers is None:
        headers = ["Name", "Net Type", "Instrument", "Channel", "Address"]

    table = Texttable()
    table.set_deco(Texttable.HEADER)
    table.set_cols_dtype(["t"] * len(headers))
    table.set_cols_align(["l"] * len(headers))
    table.header(headers)

    for rec in nets:
        table.add_row([
            rec.get("name", ""),
            rec.get("role", ""),
            rec.get("instrument", ""),
            rec.get("pin", ""),
            rec.get("address", "")
        ])

    click.echo(table.draw())


# =============================================================================
# Backend Execution Functions
# =============================================================================

def run_backend(
    ctx: click.Context,
    box: str,
    impl_script: str,
    action: str,
    **params: Any,
) -> None:
    """
    Run a backend implementation script with the given action and parameters.

    This function constructs the command data JSON and executes the
    implementation script on the box. It uses the LAGER_COMMAND_DATA
    environment variable to pass action and parameters.

    Args:
        ctx: Click context object
        box: Box IP address
        impl_script: Name of the implementation script (e.g., "scope.py")
        action: Action name to pass to the script
        **params: Additional parameters to pass to the script

    Example:
        run_backend(ctx, box_ip, "scope.py", "enable_net", netname="scope1", mcu=None)
    """
    from ..context import get_impl_path
    from ..commands.development.python import run_python_internal

    # Extract mcu from params if present (common pattern)
    mcu = params.pop("mcu", None)

    data = {
        "action": action,
        "mcu": mcu,
        "params": params,
    }

    from ..output import errors_as_json
    if errors_as_json():
        from ..output import echo_json, emit
        result = run_script_json(ctx, box, impl_script, data)
        out = {"netname": params.get("netname"), "action": action}
        out.update(result)
        echo_json(out)
        return

    run_python_internal(
        ctx,
        get_impl_path(impl_script),
        box,
        env=(f"LAGER_COMMAND_DATA={json.dumps(data)}",),
        passenv=(),
        kill=False,
        download=(),
        allow_overwrite=False,
        signum="SIGTERM",
        timeout=0,
        detach=False,
        port=(),
        org=None,
        args=(),
    )


_ANSI = None


def _plain_lines(text: str) -> list[str]:
    """The non-empty lines of a box script's output, without ANSI colours."""
    import re
    global _ANSI
    if _ANSI is None:
        _ANSI = re.compile(r"\x1b\[[0-9;]*m")
    return [line.strip() for line in _ANSI.sub("", text).splitlines() if line.strip()]


def run_script_json(ctx: click.Context, box: str, impl_script: str, data: dict,
                    timeout: int = 0) -> dict:
    """Run a box script and return its result as a dict, or die.

    For JSON output mode. The script's stdout and stderr are collected
    instead of printed. On exit 0 the result is the last stdout line that is
    a JSON object, else ``{"output": "..."}`` with the text, plus ``value``
    when the text is one number (a measurement). On another exit code the
    error envelope is printed: the last line of the script as the problem,
    the lines before it as the cause. Exit 2 stays a usage error.
    """
    from ..context import get_impl_path
    from ..commands.development.python import run_python_internal
    from ..core.utils import StreamDatatypes, normalize_exit_code
    from ..errors import die

    held = {"out": bytearray(), "err": bytearray()}

    def collect(datatype, content, state):
        if datatype == StreamDatatypes.EXIT:
            return True, normalize_exit_code(content)
        if datatype == StreamDatatypes.STDOUT:
            held["out"] += content
        elif datatype == StreamDatatypes.STDERR:
            held["err"] += content
        elif datatype == StreamDatatypes.OUTPUT:
            held["out"] += content if isinstance(content, bytes) else str(content).encode()
        return False, state

    code = run_python_internal(
        ctx, get_impl_path(impl_script), box,
        env=(f"LAGER_COMMAND_DATA={json.dumps(data)}",),
        passenv=(), kill=False, download=(), allow_overwrite=False,
        signum="SIGTERM", timeout=timeout, detach=False, port=(), org=None,
        args=(), callback=collect,
    )
    # No exit code means the stream ended early, which is no success.
    code = code if isinstance(code, int) else 1
    out = _plain_lines(held["out"].decode("utf-8", errors="replace"))
    err = _plain_lines(held["err"].decode("utf-8", errors="replace"))

    if code == 0:
        for line in reversed(out):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
        result: dict = {"output": "\n".join(out)}
        if len(out) == 1:
            try:
                result["value"] = float(out[0])
            except ValueError:
                pass
        if err:
            result["notes"] = err
        return result

    fault = None
    if code == exit_codes.BENCH_FAULT:
        # The box's excepthook writes one {"bench_fault": {...}} line before
        # it exits 12; take it out of the text and into the envelope.
        fault, err = _pop_bench_fault_line(err)
    if code == exit_codes.POLICY_DENIED:
        # Likewise {"policy_denied": {...}} before exit 11: the bench policy
        # or the net's safety limits refused what the script asked for.
        refusal, err = _pop_bench_fault_line(err, key="policy_denied")
        from ..agent.policy import policy_denied_error
        body = dict(refusal or {})
        lines = err or out
        body.setdefault("error", lines[-1] if lines else f"the box script {impl_script} was refused")
        policy_denied_error(body).die()

    lines = err or out
    problem = lines[-1] if lines else f"the box script {impl_script} failed"
    if problem.startswith("Error: "):
        problem = problem[len("Error: "):]
    if code == exit_codes.BENCH_FAULT:
        details = {}
        if fault:
            details = {key: fault[key] for key in ("instrument", "backend")
                       if fault.get(key)}
            problem = fault.get("error") or problem
        netname = (data.get("params") or {}).get("netname")
        die_bench_fault(problem, details, netname=netname, box=box)
    status = code if code in exit_codes.NAMES else exit_codes.FAILURE
    die(problem, cause="\n".join(lines[:-1]) or None, exit_code=status)


def _pop_bench_fault_line(lines: list[str], key: str = "bench_fault"
                          ) -> tuple[dict | None, list[str]]:
    """Split a box script's ``{"<key>": {...}}`` stderr line from the rest.

    ``key`` is ``bench_fault`` (exit 12) or ``policy_denied`` (exit 11).
    """
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if not line.startswith('{"%s"' % key):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        fault = parsed.get(key) if isinstance(parsed, dict) else None
        if isinstance(fault, dict):
            return fault, lines[:index] + lines[index + 1:]
    return None, lines


# =============================================================================
# Validation Helpers
# =============================================================================

def validate_positive_float(
    value: float | None,
    param_name: str,
    unit: str = "",
) -> None:
    """
    Validate that a float value is positive (if provided).

    Args:
        value: The value to validate (None is allowed)
        param_name: Name of the parameter for error message
        unit: Unit suffix for error message (e.g., "V", "A")

    Raises:
        click.BadParameter: If value is negative

    Example:
        validate_positive_float(voltage, "voltage", "V")
        validate_positive_float(current, "current", "A")
    """
    if value is not None and value < 0:
        unit_str = f"{unit}" if unit else ""
        raise click.BadParameter(
            f"{param_name.replace('_', ' ').title()} must be positive, got {value}{unit_str}"
        )


def validate_positive_parameters(**params: float | None) -> None:
    """
    Validate that all provided parameters are positive values.

    Args:
        **params: Named parameters to validate. Names containing "voltage"
                  or "ovp" use "V" as unit, others use "A".

    Raises:
        click.BadParameter: If any value is negative

    Example:
        validate_positive_parameters(voltage=3.3, ocp=0.5, ovp=5.5)
    """
    for param_name, value in params.items():
        # NaN compares false against every bound, so refuse it (and inf)
        # before the comparisons below and the callers' upper limits.
        require_finite(value, param_name)
        if value is not None and value < 0:
            if "voltage" in param_name or "ovp" in param_name:
                unit = "V"
            else:
                unit = "A"
            raise click.BadParameter(
                f"{param_name.replace('_', ' ').title()} must be positive, got {value}{unit}"
            )


def validate_protection_limits(
    voltage: float | None = None,
    current: float | None = None,
    ovp: float | None = None,
    ocp: float | None = None,
) -> None:
    """
    Validate that protection limits are not below setpoints.

    This function ensures that over-voltage protection (OVP) is not set
    lower than the voltage setpoint, and over-current protection (OCP)
    is not set lower than the current setpoint.

    Args:
        voltage: Voltage setpoint (V)
        current: Current setpoint (A)
        ovp: Over-voltage protection limit (V)
        ocp: Over-current protection limit (A)

    Raises:
        click.BadParameter: If protection limit is below setpoint

    Example:
        validate_protection_limits(voltage=3.3, ovp=5.0)  # OK
        validate_protection_limits(voltage=5.0, ovp=3.3)  # Raises error
    """
    if ovp is not None and voltage is not None and ovp < voltage:
        raise click.BadParameter(
            f"OVP limit ({ovp}V) cannot be less than voltage setpoint ({voltage}V). "
            f"Use a higher OVP value or lower the voltage first."
        )
    if ocp is not None and current is not None and ocp < current:
        raise click.BadParameter(
            f"OCP limit ({ocp}A) cannot be less than current setpoint ({current}A). "
            f"Use a higher OCP value or lower the current first."
        )


# =============================================================================
# Callback Helpers for Click Options
# =============================================================================

def parse_value_with_negatives(
    ctx: click.Context,
    param: click.Parameter,
    value: str | float | None,
) -> float | None:
    """
    Parse value, handling the case where negative values are passed with -- separator.

    Click callback function that properly handles negative float values
    that may be passed using the '--' separator to distinguish them from flags.

    Args:
        ctx: Click context object
        param: Click parameter object
        value: Value to parse (may start with '--' for negative numbers)

    Returns:
        Parsed float value or None

    Raises:
        click.BadParameter: If value cannot be parsed as float

    Example:
        @click.option("--value", callback=parse_value_with_negatives)
        def my_command(value):
            # value is now a properly parsed float
            pass
    """
    if value is None:
        return None

    # NaN compares false against every limit, and infinity is no setpoint.
    return require_finite(_parse_float_with_negatives(value))


def _parse_float_with_negatives(value: str | float) -> float:
    # Handle case where value looks like '--0.050' (negative value with -- separator)
    if isinstance(value, str) and value.startswith('--') and len(value) > 2:
        try:
            # Remove the extra '--' prefix and parse as negative
            return -float(value[2:])
        except ValueError:
            pass

    # Regular parsing
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            raise click.BadParameter(f"'{value}' is not a valid float.")

    return float(value)


# =============================================================================
# Role Constants (for reference and consistency)
# =============================================================================

# Common net roles used across the CLI
NET_ROLES = {
    "power_supply": "power-supply",
    "battery": "battery",
    "solar": "solar",
    "eload": "eload",
    "scope": "scope",
    "logic": "logic",
    "thermocouple": "thermocouple",
    "audio": "audio",
    "watt_meter": "watt-meter",
    "adc": "adc",
    "dac": "dac",
    "gpi": "gpi",
    "gpo": "gpo",
}


def get_role(role_key: str) -> str:
    """
    Get the actual role string for a role key.

    Args:
        role_key: Role key (e.g., "power_supply", "battery")

    Returns:
        Role string (e.g., "power-supply", "battery")

    Example:
        role = get_role("power_supply")  # Returns "power-supply"
    """
    return NET_ROLES.get(role_key, role_key)


def json_object(resp) -> dict | None:
    """The reply body of ``resp`` as a dict, or None when it is not a JSON object.

    A proxy in front of the box can answer with an HTML page, and a route can
    answer with a JSON array or null. ``resp.json().get(...)`` on such a body
    ends the command with a traceback instead of its own message.
    """
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def reply_object(result: dict, action: str, netname: str | None = None) -> dict:
    """The ``value`` of a box reply whose action answers with an object.

    ``post_net_command`` and ``post_box_command`` check only that the reply
    itself is an object. A null or missing ``value`` reads as ``{}``, as the
    callers' ``result.get("value") or {}`` did. Any other type (a number, a
    list, a string) is a clean error here, not a TypeError or AttributeError
    traceback where the caller splats or ``.get()``s it.
    """
    value = result.get("value")
    if value is None:
        return {}
    if not isinstance(value, dict):
        from ..errors import die
        where = f" for net '{netname}'" if netname else ""
        die(f"box returned an unexpected {action} reply{where}: "
            f"a {type(value).__name__}, not an object.")
    return value


def reading_float(value, netname: str, quantity: str) -> float:
    """``value`` from a /net/command reply as a float, or exit with an error.

    The box replaces a NaN or infinite reading with null before it sends the
    reply, so a reply can succeed with ``"value": null``. ``float(None)``
    would end the command with a traceback, as would a string, list or object
    that is not a number. ``quantity`` names what was read
    ("voltage", "temperature", ...) for the message.
    """
    number = None
    if value is not None and not isinstance(value, (bool, list, dict)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = None
    if number is None or not math.isfinite(number):
        from ..errors import die
        die(f"box returned no {quantity} reading for net '{netname}'",
            cause="The instrument's reading was not a finite number "
                  f"(the box sent {value!r}).")
    return number


def split_value_from_net(box_ip: str, netname: str | None, value: str | None,
                         default: str | None, role: str,
                         looks_like_value) -> tuple[str | None, str | None]:
    """Read ``lager dac 3.3`` as the default net and value ``3.3``.

    NET_NAME and the value are both optional positionals, so a lone value
    lands in NET_NAME. It is taken as the value when it looks like one, a
    ``default`` net is set, and no net of ``role`` has that name;
    a net named like a value still wins. ``lager dmm`` applies the same rule
    to its function argument.
    """
    if value is not None or netname is None or not looks_like_value(netname.strip()):
        return netname, value
    if default is None or default == netname:
        return netname, value
    token = netname.strip()
    if any(n.get("name") == token and n.get("role") == role for n in fetch_nets(box_ip)):
        return netname, value
    return default, token


# =============================================================================
# Net Existence Validation
# =============================================================================

def validate_net_exists(
    ctx: click.Context,
    box: str,
    netname: str,
    role: str,
    exit_on_error: bool = True,
) -> dict | None:
    """
    Validate that a net exists with the specified role.

    This function checks if the specified net exists on the box and has
    the expected role. If not found, it displays a helpful error message
    listing available nets of that role.

    Args:
        ctx: Click context object
        box: Box IP address
        netname: Name of the net to validate
        role: Expected role (e.g., 'adc', 'dac', 'power-supply')
        exit_on_error: If True, exits on failure: 3 (not found) or 4 (box
                       unreachable), per cli.exit_codes

    Returns:
        Net dict if found, None if not found and exit_on_error=False

    Example:
        net = validate_net_exists(ctx, box_ip, "adc1", "adc")
        if net is None:
            return  # Error already displayed
    """
    # A role may be several: a scope net and a scope-channel net are both
    # reached by `lager scope`, and which one a command needs is settled on
    # the box, where the action is known.
    roles = (role,) if isinstance(role, str) else tuple(role)
    shown = " or ".join("'%s'" % r for r in roles)

    records, reachable = fetch_nets_checked(box)
    nets = [r for r in records if r.get("role") in roles]
    matching = next((n for n in nets if n.get('name') == netname), None)

    if not matching:
        # An unreachable box also yields an empty listing. Reporting that as
        # "net not found" — and then telling the user to create a net that
        # already exists on the box — points the diagnosis at the wrong thing.
        from .. import exit_codes
        from ..output import errors_as_json, echo_error_envelope
        as_json = errors_as_json()
        # Fixes name the box as the caller did (`--box bench-1`), not its IP.
        label = _box_label(ctx, box)

        if not reachable:
            problem = (f"cannot reach box at {box}:{NET_HTTP_PORT}, so net "
                       f"'{netname}' is unverified. Check network/Tailscale "
                       f"and that the box is online and updated.")
            if as_json:
                echo_error_envelope(problem, exit_code=exit_codes.UNREACHABLE,
                                    fixes=[f"lager hello --box {label}"])
            else:
                click.secho(f"Error: {problem}", fg='red', err=True)
            if exit_on_error:
                ctx.exit(exit_codes.UNREACHABLE)
            return None

        available = [n.get('name') for n in nets]
        # Named by role where there is only one, which is every caller but
        # the scope: "Available scope or scope-channel nets" reads worse
        # than listing them, and which of the two a net is does not change
        # how it is typed.
        what = f"{roles[0]} nets" if len(roles) == 1 else "nets"
        create = f"lager nets add [NAME] {roles[0]} [DEVICE] [ADDRESS]"
        if as_json:
            echo_error_envelope(
                f"Net '{netname}' with role {shown} not found",
                exit_code=exit_codes.NOT_FOUND,
                cause=(f"Available {what}: {', '.join(available)}" if available
                       else f"No {roles[0]} nets configured."),
                fixes=([f"lager nets --box {label} --json"] if available
                       else [f"Create one: {create}"]),
            )
        else:
            click.secho(f"Error: Net '{netname}' with role {shown} not found", fg='red', err=True)
            if available:
                click.secho(f"Available {what}: {', '.join(available)}", err=True)
            else:
                click.secho(f"No {roles[0]} nets configured. Create one with:", err=True)
                click.secho(f"  {create}", err=True)
        if exit_on_error:
            ctx.exit(exit_codes.NOT_FOUND)
        return None
    return matching


def _box_label(ctx, box_ip):
    """The ``--box`` value the caller gave on this command or a parent
    group, else ``box_ip``."""
    while ctx is not None:
        value = (getattr(ctx, 'params', None) or {}).get('box')
        if isinstance(value, str) and value:
            return value
        ctx = ctx.parent
    return box_ip


def missing_net_error(box, netname, role, available, reachable=True):
    """The LagerError for a net a command needs and the box does not have.

    For commands that read the net list themselves instead of calling
    :func:`validate_net_exists`. ``netname`` None means the command wanted
    any net of ``role`` and there is none. An unreachable box exits
    ``UNREACHABLE`` (4), not ``NOT_FOUND`` (3), because the net may exist.
    """
    from .. import exit_codes
    from ..errors import LagerError
    create = f"lager nets add {netname or '[NAME]'} {role} [DEVICE] [ADDRESS]"
    if not reachable:
        return LagerError(
            f"Cannot reach box at {box}:{NET_HTTP_PORT}, so its {role} nets are unverified.",
            fixes=['Check the network or Tailscale, and that the box is online.',
                   f'lager hello --box {box}'],
            exit_code=exit_codes.UNREACHABLE,
        )
    problem = (f"{role.upper() if role == 'uart' else role.capitalize()} net "
               f"'{netname}' not found" if netname else f"No {role} nets found")
    return LagerError(
        problem,
        cause=(f"Available {role} nets: {', '.join(available)}" if available
               else f"No {role} nets are configured on {box}."),
        fixes=([] if available else [
            f"Find the instrument: lager instruments --box {box}",
            f"Create the net: {create}",
        ]),
        exit_code=exit_codes.NOT_FOUND,
    )


def validate_range(
    ctx: click.Context,
    value: float,
    min_val: float,
    max_val: float,
    param_name: str,
    unit: str = "",
) -> None:
    """
    Validate that a value is within the specified range.

    Args:
        ctx: Click context object
        value: The value to validate
        min_val: Minimum allowed value
        max_val: Maximum allowed value
        param_name: Name of the parameter for error message
        unit: Unit suffix for error message (e.g., "V", "A", "%")

    Example:
        validate_range(ctx, soc, 0, 100, "SOC", "%")
        validate_range(ctx, voltage, 0, 10, "voltage", "V")
    """
    if value < min_val or value > max_val:
        unit_str = f" {unit}" if unit else ""
        click.secho(
            f"Error: {param_name} must be between {min_val} and {max_val}{unit_str}, got {value}",
            fg='red', err=True
        )
        ctx.exit(1)
