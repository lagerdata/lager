# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.commands.utility.webcam

Webcam streaming commands for viewing live camera feeds from box devices.

Migrated from cli/webcam/commands.py to cli/commands/utility/webcam.py.
"""

import base64
import os
import re
import time
from datetime import datetime
from urllib.parse import quote

import click
from ...context import get_default_box, get_default_net
from ...core.net_group import NetGroupHelpMixin
from ...core.net_helpers import list_nets_by_role, post_net_command, reply_object
from ...core.param_types import FINITE_FLOAT, FiniteFloatRange, FiniteFloats

# The box saves webcam nets with role "webcam" (NetType.from_role); the CLI
# historically filtered on "camera", so listing never matched anything.
WEBCAM_ROLE = "webcam"

# Timeout for webcam commands (seconds)
WEBCAM_TIMEOUT = 30
# A full-resolution still reopens the camera twice; the box allows it 30 s.
WEBCAM_STILL_TIMEOUT = 45
# Added to a recording's length: the box waits 15 s more than that for the
# stream, and then sends the video.
WEBCAM_RECORD_MARGIN = 30
# A recording whose camera delivered no new frame for longer than this gets a
# warning. A camera in low light can take a second for each frame.
RECORD_STALL_S = 2.0


# Positions on the picture, as fractions of it.
POINT = FiniteFloats("X", "Y")
MOVE = FiniteFloats("DX", "DY")
REGION = FiniteFloats("X1", "Y1", "X2", "Y2")


def _get_box_ip_address(ctx: click.Context, box: str = None) -> str:
    """
    Get the box IP address from various sources, acquiring an ephemeral lock.

    Priority:
    1. Explicit --box option (check local boxes first)
    2. Default box from context

    Returns:
        IP address string
    """
    from ...core.net_helpers import resolve_box_locked

    return resolve_box_locked(ctx, box, 'webcam')


def _resolve_box(ctx, box, read_only=False):
    """Resolve box name to IP address if it's a local box."""
    from ...box_storage import resolve_and_validate_box
    return resolve_and_validate_box(ctx, box, read_only=read_only)


# A viewer link carries the token in its query string, and nothing can
# refresh it there. Refresh before printing one unless at least this much of
# the token's lifetime is left, so "open within N minutes" is close to the
# full lifetime every time instead of whatever the cached token had left.
LINK_TOKEN_MIN_REMAINING = 0.5


def _gated_token(box_ip):
    """(auth_url, access_token) for an access-gated box, else (None, None).

    ``access_token`` is None when the box is gated but nothing is stored
    for its auth server -- the user has not run ``lager login`` yet. Call
    this once per command and pass the result to :func:`_viewer_url` and
    :func:`_gated_link_note`, so every link and the note agree on one token.
    """
    from ... import gateway_auth
    url = gateway_auth.auth_server_for_box(box_ip)
    if not url:
        return None, None
    return url, gateway_auth.access_token_for(
        url, min_remaining_fraction=LINK_TOKEN_MIN_REMAINING)


def _open_in_browser(url, shown=True):
    """Open ``url`` in the user's browser; say so on stderr if none opened.

    ``webbrowser.open`` returns False when it finds no browser (over SSH, or
    on a headless machine) and can raise when one fails to start. ``shown``
    says whether the caller printed this same link: if it printed the link
    without its sign-in token, opening that one by hand will not work, so
    the message says what to do instead.
    """
    import webbrowser
    try:
        opened = webbrowser.open(url)
        reason = "no browser was found"
    except Exception as e:  # webbrowser.Error, or OSError from a launcher
        # A launcher can echo its argv, and the URL may carry a token.
        opened, reason = False, _redact_token(str(e))
    if not opened:
        tail = ("open the link above yourself." if shown else
                "run this command in a terminal to see a link you can open.")
        click.secho(f"The browser did not open ({reason}); {tail}",
                    fg="red", err=True)
    return bool(opened)


def _redact_token(text):
    """``text`` with the value of every ``token=`` query parameter removed."""
    return re.sub(r"(token=)[^&\s'\"]+", r"\1REDACTED", text)


def _token_output_allowed():
    """True when a link that carries a sign-in token may be printed.

    Only when a person reads the output: stdout is a terminal, the output
    is not JSON, and LAGER_NONINTERACTIVE is not set. Output that is piped,
    parsed by an agent or kept in a CI log never gets the token, because a
    token in a transcript or a log lets anyone who reads it use the box.
    """
    from ... import output
    return (output.stdout_is_tty() and output.prompts_allowed()
            and not output.errors_as_json())


def _viewer_url(url, gate):
    """The stream URL as a browser can open it.

    A gated box only admits requests that carry a sign-in token, and a
    browser cannot attach one from a plain link, so the token rides in the
    query string; the gateway swaps it for a session cookie on first
    contact. ``gate`` is :func:`_gated_token`'s result. Ungated boxes get
    the URL untouched.
    """
    _auth_url, token = gate
    if not url or not token:
        return url
    sep = '&' if '?' in url else '?'
    return f"{url}{sep}token={quote(token, safe='')}"


def _display_url(url, gate):
    """The link to print: :func:`_viewer_url`'s, or the bare URL.

    The token is left out unless :func:`_token_output_allowed`. The browser
    always gets the full link from :func:`_viewer_url`.
    """
    return _viewer_url(url, gate) if _token_output_allowed() else url


def _token_withheld(gate):
    """True when a sign-in token exists but the printed link leaves it out."""
    return bool(gate[1]) and not _token_output_allowed()


def _gated_link_note(gate, box_label, refresh=None, links=1, opener=None):
    """Print what a tokenised link needs, directly under the link(s).

    Returns False, printing nothing, for an ungated box, so the caller can
    print its own "open this in your browser" line instead.

    The note promises only how long the link can still be *opened*. Opening
    it trades the token for a gateway session, and how long that session
    lasts depends on the gateway: an older one ends it with the token, a
    newer one keeps it for up to a day. The CLI cannot tell which it is
    talking to, so it says what to run if the viewer asks for sign-in again.

    ``refresh`` is the command that prints a fresh link; the webcam's when
    not given. ``links`` is how many links were printed, for the grammar.
    ``opener`` is the command that opens the link in a browser, named when
    the printed link leaves the token out (see :func:`_display_url`).
    """
    auth_url, token = gate
    if not auth_url:
        return False
    refresh = refresh or f"lager webcam url --box {box_label}"
    one = links == 1
    if not token:
        click.secho(
            f"This box is access-gated and no sign-in is stored for it, so "
            f"{'the link' if one else 'these links'} will not open. "
            f"Run: lager login {auth_url}",
            fg="yellow",
        )
        return True
    if _token_withheld(gate):
        opener = opener or f"lager webcam url --open --box {box_label}"
        click.secho(
            f"This box needs sign-in. The sign-in token is not printed, "
            f"because this output does not go to a terminal. "
            f"To open {'the link' if one else 'the links'} signed in, run: "
            f"{opener}",
            fg="yellow",
        )
        return True
    from ... import gateway_auth
    it = "it" if one else "they"
    if gateway_auth.pinned_token():
        # A pinned token is opaque: there is no `exp` to read, so a minute
        # count would report a token minted for a week as one minute.
        click.secho(
            f"Open {'this link' if one else 'these links'} while the token in "
            f"{gateway_auth.PINNED_TOKEN_ENV} is valid; "
            f"{it} {'carries' if one else 'carry'} that token.\n"
            f"If the viewer later asks for sign-in, run with a valid token: "
            f"{refresh}",
            fg="yellow",
        )
        return True
    remaining = gateway_auth._token_expires_at(token) - time.time()
    minutes = max(1, round(remaining / 60))
    click.secho(
        f"Open {'this link' if one else 'these links'} within {minutes} "
        f"minute{'' if minutes == 1 else 's'}; "
        f"{it} {'carries' if one else 'carry'} your sign-in.\n"
        f"If {it} {'has' if one else 'have'} expired, or the viewer later asks "
        f"for sign-in, run: {refresh}",
        fg="yellow",
    )
    return True


def _describe_origin(result):
    """'started via cli by alice' for a stream record, or '' if unknown."""
    source = result.get("source")
    if not source:
        return ""
    text = f"started via {source}"
    if result.get("started_by"):
        text += f" by {result['started_by']}"
    return text


def _list_webcam_nets(ctx, box):
    """Get list of webcam nets from box (GET :9000/nets/list)."""
    return list_nets_by_role(ctx, box, WEBCAM_ROLE)


def _display_webcam_nets(ctx, box):
    """Display webcam nets in a table, or as JSON in JSON output mode."""
    from ...core.net_helpers import display_nets_table
    display_nets_table(_list_webcam_nets(ctx, box),
                       empty_message="No webcam nets found on this box.")


def _post_webcam(ctx: click.Context, box_ip: str, net_name: str, action: str,
                 http_timeout: float = WEBCAM_TIMEOUT, **extra) -> dict:
    """POST one webcam action to :9000/net/command and return the response."""
    return post_net_command(
        ctx, box_ip, net_name, action,
        role=WEBCAM_ROLE, quiet=True, http_timeout=http_timeout,
        # Every action name here is one this file chose, so a box that does
        # not know it is an older box.
        unknown_means_old_box=True,
        # The box builds the viewer URL from this IP (the address the user
        # reaches the box at), not the container-internal hostname.
        box_ip=box_ip,
        **extra,
    )


def _start_params():
    """Origin fields recorded on the stream so other surfaces can label it."""
    from ...box_storage import get_lager_user
    return {"source": "cli", "started_by": get_lager_user()}


def _try_post_webcam(ctx, box_ip, net_name, action, **extra):
    """Like _post_webcam but returns None on failure instead of exiting.

    Used by the *-all commands so one broken webcam doesn't abort the rest;
    post_net_command has already printed the error before raising.
    """
    try:
        result = _post_webcam(ctx, box_ip, net_name, action, **extra)
        # A value that is not an object fails this webcam only, like an error
        # reply; the callers then read it with `.get("value") or {}`.
        reply_object(result, action, net_name)
        return result
    except SystemExit:
        return None


def _run_webcam_command(ctx: click.Context, box_ip: str, action: str, net_name: str = None) -> dict:
    """
    Execute webcam command via the box HTTP API (POST :9000/net/command).

    Single-net actions (start/stop) map directly onto the box's webcam role;
    the *-all actions iterate the box's webcam nets client-side.

    Args:
        ctx: Click context
        box_ip: Box IP address
        action: start, stop, start-all, stop-all, or url-all
        net_name: Name of the webcam net (single-net actions only)

    Returns:
        dict: Result in the same shape the old impl script produced

    Raises:
        SystemExit: On command failure (single-net actions)
    """
    if action == "start":
        result = _post_webcam(ctx, box_ip, net_name, "start", **_start_params())
        value = reply_object(result, "start", net_name)
        return {
            "ok": True,
            "url": value.get("url"),
            "port": value.get("port"),
            "already_running": value.get("already_running", False),
        }

    if action == "stop":
        result = _post_webcam(ctx, box_ip, net_name, "stop")
        value = reply_object(result, "stop", net_name)
        return {"ok": value.get("stopped", False),
                "message": result.get("message")}

    if action in ("start-all", "stop-all", "url-all"):
        webcam_nets = [n.get("name") for n in _list_webcam_nets(ctx, box_ip)]
        if not webcam_nets:
            return {"ok": True, "message": "No webcam nets found", "results": []}

        results = []
        for net in webcam_nets:
            if action == "start-all":
                result = _try_post_webcam(ctx, box_ip, net, "start", **_start_params())
                if result is None:
                    results.append({"net": net, "success": False, "error": "failed"})
                else:
                    value = result.get("value") or {}
                    results.append({
                        "net": net,
                        "success": True,
                        "url": value.get("url"),
                        "already_running": value.get("already_running", False),
                    })
            elif action == "stop-all":
                result = _try_post_webcam(ctx, box_ip, net, "stop")
                if result is None:
                    results.append({"net": net, "success": False, "error": "failed"})
                else:
                    stopped = (result.get("value") or {}).get("stopped", False)
                    results.append({"net": net, "success": True,
                                    "was_running": stopped})
            else:  # url-all
                result = _try_post_webcam(ctx, box_ip, net, "status")
                if result is None:
                    continue
                value = result.get("value") or {}
                if value.get("running"):
                    results.append({
                        "net": net,
                        "url": value.get("url"),
                        "port": value.get("port"),
                        "video_device": value.get("video_device"),
                        "source": value.get("source"),
                        "started_by": value.get("started_by"),
                    })

        if action == "url-all" and not results:
            return {"ok": True, "message": "No active webcam streams", "results": []}
        return {"ok": True, "results": results}

    raise click.UsageError(f"Unknown webcam action: {action}")


def _json_mode() -> bool:
    from ...output import errors_as_json
    return errors_as_json()


def _emit_json(data: dict, box_ip: str, opener: str | None = None) -> None:
    """Print a webcam result in JSON mode: bare links, never the sign-in token.

    On an access-gated box ``sign_in`` says the links need a sign-in, and
    ``open_with`` names the command that opens them signed in.
    """
    from ...output import echo_json, emit
    if _gated_token(box_ip)[0]:
        data["sign_in"] = "required"
        if opener:
            data["open_with"] = opener
    echo_json(data)


class WebcamGroup(NetGroupHelpMixin, click.Group):
    """Custom Group that handles optional NETNAME before subcommand"""

    def parse_args(self, ctx, args):
        """Override parse_args to handle NETNAME before subcommand"""
        # List of commands that don't require NETNAME
        command_names = ['url', 'start-all', 'stop-all']

        # Check if first argument is a command name (without NETNAME)
        if args and args[0] in command_names:
            # No NETNAME provided, just parse normally
            return super().parse_args(ctx, args)

        # Check if we have at least 2 args and second one is a command
        if len(args) >= 2 and args[1] in list(self.commands.keys()):
            # First arg is NETNAME, second is command
            netname = args[0]
            ctx.obj.netname = netname
            # Remove NETNAME from args and continue parsing
            return super().parse_args(ctx, args[1:])

        # NETNAME followed by something that is not a command: click would
        # report the net name as the unknown command.
        if (len(args) >= 2 and args[0] not in self.commands
                and not args[0].startswith('-') and not args[1].startswith('-')):
            ctx.fail(f"No such command '{args[1]}'. Commands for a net: "
                     f"{', '.join(c for c in sorted(self.commands) if c not in command_names)}.")

        # Check if first argument is a command but no NETNAME provided
        if args and args[0] in list(self.commands.keys()):
            # Try to get default netname
            netname = get_default_net(ctx, 'webcam')
            if netname:
                ctx.obj.netname = netname
            # Continue parsing normally
            return super().parse_args(ctx, args)

        # Default parsing
        return super().parse_args(ctx, args)


@click.group(name="webcam", cls=WebcamGroup, invoke_without_command=True)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def webcam(ctx, box):
    """Manage webcam streams"""
    # If no subcommand was provided
    if ctx.invoked_subcommand is None:
        if box:
            # List webcam nets for the specified box
            target_box = _resolve_box(ctx, box, read_only=True)
            _display_webcam_nets(ctx, target_box)
        else:
            # Show help if no --box and no subcommand
            click.echo(ctx.get_help())


webcam.net_examples = [
    "lager webcam cam1 start --box <BOX>",
    "lager webcam cam1 start --open --box <BOX>  (also open it in a browser)",
    "lager webcam cam1 status --box <BOX>   (is it running, and what does it show)",
    "lager webcam cam1 snapshot --box <BOX> --out frame.jpg",
    "lager webcam cam1 snapshot --grid --box <BOX>  (with coordinates to read off)",
    "lager webcam cam1 snapshot --region 0.5,0.3,0.7,0.5 --full-res --box <BOX>",
    "lager webcam cam1 view --center 0.6,0.4 --zoom 4 --box <BOX>",
    "lager webcam cam1 record --duration 10 --out clip.mp4 --box <BOX>",
    "lager webcam cam1 stop --box <BOX>",
    "lager webcam url --box <BOX>           (URLs of active streams)",
    "lager webcam start-all --box <BOX>     (no NET_NAME needed)",
]


@click.command(name="start")
@click.option("--box", help="Lager Box name or IP")
@click.option("--open", "open_browser", is_flag=True,
              help="Also open the stream in your web browser")
@click.pass_context
def webcam_start(ctx, box, open_browser):
    """
    Start webcam stream

    On a stream that is already running this changes nothing on the box, so
    `start --open` is also how to reopen the viewer with a fresh link.
    """
    # Get netname from parent context
    net_name = getattr(ctx.obj, "netname", None)
    if not net_name:
        raise click.UsageError(
            "NET_NAME required.\n\n"
            "Usage: lager webcam [NET_NAME] start --box [BOX_NAME]\n"
            "Example: lager webcam webcam1 start --box my-box"
        )

    # Use parent context for get_default_box to access the correct params
    box_ip = _get_box_ip_address(ctx.parent, box)

    if _json_mode():
        result = _run_webcam_command(ctx, box_ip, "start", net_name)
        if open_browser:
            gate = _gated_token(box_ip)
            _open_in_browser(_viewer_url(result['url'], gate), shown=False)
        label = box if box is not None else box_ip
        _emit_json({"netname": net_name, "url": result.get("url"),
                    "port": result.get("port"),
                    "already_running": bool(result.get("already_running"))}, box_ip,
                   f"lager webcam {net_name} start --open --box {label}")
        return

    click.echo(f"Starting webcam stream for net '{net_name}' on {box_ip}...")

    result = _run_webcam_command(ctx, box_ip, "start", net_name)

    if result.get("already_running"):
        click.secho(f"Stream already running for '{net_name}'", fg="yellow")
    else:
        click.secho(f"Stream started successfully", fg="green")

    # The label the user typed is what they can retype -- box_ip may be a
    # name they never saw.
    label = box if box is not None else box_ip
    gate = _gated_token(box_ip)
    click.echo()
    click.secho("Webcam URL:", fg="cyan", bold=True)
    # On a line of its own so a triple-click copies the link and nothing else.
    shown = _display_url(result['url'], gate)
    click.secho(shown, fg="cyan", bold=True)
    opener = f"lager webcam {net_name} start --open --box {label}"
    withheld = _token_withheld(gate)
    # With --open and a withheld token, the note would only say to use --open.
    if not (open_browser and withheld):
        if not _gated_link_note(gate, label, opener=opener) and not open_browser:
            click.echo("Open this URL in your browser to view the live feed.")
    if open_browser:
        _open_in_browser(_viewer_url(result['url'], gate), shown=not withheld)
    click.echo()
    # NETNAME comes before the subcommand.
    click.echo(f"To stop the stream: lager webcam {net_name} stop --box {label}")


@click.command(name="url")
@click.option("--box", help="Lager Box name or IP")
@click.option("--open", "open_browser", is_flag=True,
              help="Also open each stream in your web browser")
@click.pass_context
def webcam_url(ctx, box, open_browser):
    """
    Print URLs of all active webcam streams

    On an access-gated box the printed links carry your sign-in only when
    the output goes to a terminal. Use --open to open them signed in.
    """
    # Use parent context for get_default_box to access the correct params
    box_ip = _get_box_ip_address(ctx.parent, box)

    result = _run_webcam_command(ctx, box_ip, "url-all", None)

    if _json_mode():
        streams = result.get("results") or []
        if open_browser:
            gate = _gated_token(box_ip)
            for r in streams:
                _open_in_browser(_viewer_url(r['url'], gate), shown=False)
        label = box if box is not None else box_ip
        _emit_json({"streams": streams}, box_ip, f"lager webcam url --open --box {label}")
        return

    if not result.get("results"):
        click.secho("No active webcam streams found", fg="yellow")
        return

    gate = _gated_token(box_ip)
    click.echo(f"Active webcam streams on {box_ip}:")

    for r in result["results"]:
        click.echo()
        click.secho(f"{r['net']}:", fg="green", bold=True)
        click.echo(f"  Port: {r['port']}")
        click.echo(f"  Device: {r['video_device']}")
        origin = _describe_origin(r)
        if origin:
            click.echo(f"  Origin: {origin}")
        # Last and on a line of its own, so the note can sit right under it.
        click.secho(f"  {_display_url(r['url'], gate)}", fg="cyan")
    label = box if box is not None else box_ip
    withheld = _token_withheld(gate)
    if not (open_browser and withheld):
        _gated_link_note(gate, label, links=len(result["results"]))
    if open_browser:
        for r in result["results"]:
            _open_in_browser(_viewer_url(r['url'], gate), shown=not withheld)


def _require_net(ctx, command, example_tail=""):
    """The net name the group parsed, or a usage error that shows the form."""
    net_name = getattr(ctx.obj, "netname", None)
    if not net_name:
        raise click.UsageError(
            "NET_NAME required.\n\n"
            f"Usage: lager webcam [NET_NAME] {command} --box [BOX_NAME]\n"
            f"Example: lager webcam webcam1 {command}{example_tail} --box my-box"
        )
    return net_name


def _span(region):
    """'x 0.465 to 0.715, y 0.285 to 0.535' for a region dict."""
    return (f"x {region['x1']:g} to {region['x2']:g}, "
            f"y {region['y1']:g} to {region['y2']:g}")


def _view_line(view):
    """'zoom 4x, center 0.59,0.41, rotation 90, flipped left to right'."""
    return (f"zoom {view['zoom']:g}x, center {view['x']:g},{view['y']:g}, "
            f"rotation {view['rotate']}"
            + (", flipped left to right" if view.get("flip_h") else "")
            + (", flipped top to bottom" if view.get("flip_v") else ""))


@click.command(name="snapshot")
@click.option("--box", help="Lager Box name or IP")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, writable=True),
              help="Where to write the JPEG (default: <NET>-<timestamp>.jpg)")
@click.option("--region", type=REGION,
              help="Save only this part of the picture, as fractions of it "
                   "(0,0 is the top left, 1,1 the bottom right)")
@click.option("--center", type=POINT,
              help="With --zoom: the point to zoom in on, as fractions of the picture")
@click.option("--zoom", type=FiniteFloatRange(1, 32), metavar="N",
              help="With --center: how many times closer to that point")
@click.option("--full-res", is_flag=True,
              help="Take the frame at the camera's largest resolution. "
                   "The stream stops for 2 to 4 seconds")
@click.option("--max-size", type=click.IntRange(min=16), metavar="PIXELS",
              help="Scale the picture down to this many pixels on its longer side")
@click.option("--grid", is_flag=True,
              help="Draw a coordinate grid, labeled in the fractions that "
                   "--region and --center take")
@click.option("--fresh", is_flag=True,
              help="Wait for a frame that the camera took after this command started")
@click.pass_context
def webcam_snapshot(ctx, box, out_path, region, center, zoom, full_res, max_size,
                    grid, fresh):
    """
    Save one frame from a running webcam stream as a JPEG.

    This is the right way for scripts and assistants to look at the bench:
    the frame comes back over the box's command endpoint, so nothing but
    that endpoint has to be reachable — the stream's own port is never
    dialled. The stream must already be running (``lager webcam NET start``).

    With no options the frame is the picture that the stream shows. --region,
    or --center with --zoom, saves part of the picture instead, and does not
    change the stream for the people who watch it. Add --full-res to that for
    the most detail the camera has. A frame taken after `view` changed the
    picture always shows the change.
    """
    net_name = _require_net(ctx, "snapshot", " --out frame.jpg")
    if (center is None) != (zoom is None):
        raise click.UsageError("--center and --zoom go together: the point, and how far to zoom in on it.")
    if region is not None and center is not None:
        raise click.UsageError("Give --region, or --center with --zoom, not both.")
    _require_out_folder(out_path)

    options = {}
    if region is not None:
        options["region"] = list(region)
    if center is not None:
        options["center"], options["zoom"] = list(center), zoom
    if max_size is not None:
        options["max_size"] = max_size
    for name, on in (("grid", grid), ("fresh", fresh), ("full_res", full_res)):
        if on:
            options[name] = True

    box_ip = _get_box_ip_address(ctx.parent, box)
    label = box if box is not None else box_ip
    result = _post_webcam(ctx, box_ip, net_name, "snapshot",
                          http_timeout=WEBCAM_STILL_TIMEOUT if full_res else WEBCAM_TIMEOUT,
                          **options)
    value = reply_object(result, "snapshot", net_name)
    encoded = value.get("jpeg_base64")
    from ...errors import die
    if not encoded:
        die("the box returned no image data.",
            fixes=[f"lager webcam {net_name} start --box {label}"])
    frame = value.get("frame")
    if options and not isinstance(frame, dict):
        # A box without these options ignores them and sends the stream's
        # picture. Saved, it would pass for the picture that was asked for.
        from ... import exit_codes
        die("this box does not support the snapshot options: it sent the "
            "stream's picture, which was not saved.",
            fixes=[f"lager update --box {label}"], exit_code=exit_codes.NOT_SUPPORTED)
    data = base64.b64decode(encoded)

    if not out_path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = f"{net_name}-{stamp}.jpg"
    with open(out_path, "wb") as f:
        f.write(data)

    def human(_):
        detail = f"{len(data)} bytes"
        if isinstance(frame, dict) and frame.get("width"):
            detail += f", {frame['width']}x{frame['height']}"
            if isinstance(frame.get("region"), dict):
                detail += f", {_span(frame['region'])}"
        click.echo(f"Saved {out_path} ({detail})")

    from ...output import emit
    emit({"netname": net_name, "path": out_path, "bytes": len(data),
          "frame": frame if isinstance(frame, dict) else None}, human)


def _require_out_folder(out_path):
    """A usage error if the folder of ``--out`` does not exist.

    Checked before the box is asked: a full-resolution still stops the
    stream, and a recording takes its whole length, for a file that cannot
    be saved.
    """
    folder = os.path.dirname(os.path.abspath(out_path)) if out_path else None
    if folder and not os.path.isdir(folder):
        raise click.UsageError(f"The folder for --out does not exist: {folder}")


@click.command(name="record")
@click.option("--box", help="Lager Box name or IP")
@click.option("--duration", type=FiniteFloatRange(0.5, 60), default=5.0, show_default=True,
              metavar="SECONDS", help="How long to record, 0.5 to 60 seconds")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, writable=True),
              help="Where to write the video (default: <NET>-<timestamp>.mp4)")
@click.option("--fps", type=FiniteFloatRange(1, 60), metavar="N",
              help="Frames per second, 1 to 60 (default: the rate of the stream's "
                   "mode, 30 at most)")
@click.option("--max-size", type=click.IntRange(min=16), metavar="PIXELS",
              help="The longer side of the video in pixels (default: 640). "
                   "A larger picture is scaled down")
@click.pass_context
def webcam_record(ctx, box, duration, out_path, fps, max_size):
    """
    Record a short video of a running webcam stream as an .mp4 file.

    The video shows what the stream shows, with its zoom and pan, for
    --duration seconds. The command returns when the recording is over. The
    video comes back over the box's command endpoint, as a snapshot does.
    The stream must already be running (``lager webcam NET start``).

    The video is MPEG-4. It keeps the time of the scene: when the camera
    delivers fewer frames than --fps, frames repeat.
    """
    net_name = _require_net(ctx, "record", " --duration 10 --out clip.mp4")
    _require_out_folder(out_path)
    options = {"duration": duration}
    if fps is not None:
        options["fps"] = fps
    if max_size is not None:
        options["max_size"] = max_size

    box_ip = _get_box_ip_address(ctx.parent, box)
    label = box if box is not None else box_ip
    value = reply_object(
        _post_webcam(ctx, box_ip, net_name, "record",
                     http_timeout=duration + WEBCAM_RECORD_MARGIN, **options),
        "record", net_name)
    encoded, video = value.get("mp4_base64"), value.get("video")
    if not encoded or not isinstance(video, dict):
        from ...errors import die
        die("the box returned no video.",
            fixes=[f"lager webcam {net_name} status --box {label}"])
    data = base64.b64decode(encoded)
    plays_s, stalled_s = video.get("duration_s") or 0, video.get("stalled_s") or 0

    if not out_path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = f"{net_name}-{stamp}.mp4"
    with open(out_path, "wb") as f:
        f.write(data)

    from ...output import emit, warn
    lower = "Record with a lower --fps or --max-size."
    if video.get("truncated") == "slow":
        warn(f"The box did not encode every frame in time: the video plays for {plays_s:g} s "
             f"of the {duration:g} s, and too fast. {lower}")
    elif video.get("truncated"):
        warn(f"The recording stopped after {plays_s:g} s of {duration:g} s: "
             f"the video reached the size limit. {lower}")
    if stalled_s > RECORD_STALL_S:
        warn(f"The camera delivered no new frame for {stalled_s:g} s of the recording. "
             "The video shows a still picture for that time.",
             fixes=[f"lager webcam {net_name} status --box {label}"])

    def human(_):
        click.echo(f"Saved {out_path} ({len(data)} bytes, "
                   f"{video.get('width')}x{video.get('height')}, {plays_s:g} s at "
                   f"{video.get('fps') or 0:g} fps, {video.get('camera_frames')} camera frames)")

    emit({"netname": net_name, "path": out_path, "bytes": len(data), "video": video}, human)


@click.command(name="status")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def webcam_status(ctx, box):
    """
    Show if the stream runs, and what its picture shows

    For a running stream: the port, the camera, the capture size and the
    measured frame rate, the age of the newest frame, the zoom, and the part
    of the picture on screen. A stream opens its camera for the first
    snapshot or viewer, so a new stream has no frames until then.
    """
    net_name = _require_net(ctx, "status")
    box_ip = _get_box_ip_address(ctx.parent, box)
    label = box if box is not None else box_ip
    value = reply_object(_post_webcam(ctx, box_ip, net_name, "status", detail=True),
                         "status", net_name)
    data = {"netname": net_name, "running": bool(value.get("running"))}
    if data["running"]:
        for key in ("url", "port", "video_device", "source", "started_by"):
            data[key] = value.get(key)
        data["stream"] = value.get("stream") if isinstance(value.get("stream"), dict) else None

    def human(_):
        if not data["running"]:
            click.secho(f"{net_name}: this net has no stream.", fg="yellow")
            click.echo(f"To start it: lager webcam {net_name} start --box {label}")
            return
        origin = _describe_origin(data)
        click.secho(f"{net_name}: streaming on port {data['port']} ({data['video_device']})"
                    + (f", {origin}" if origin else ""), fg="green")
        stream = data["stream"]
        if stream is None or stream.get("zoom") is None:
            click.echo("  This stream does not report its view. Update the box, "
                       "then stop the stream and start it again.")
            return
        mode = stream.get("mode") or {}
        age = stream.get("frame_age")
        click.echo(f"  Camera: {stream.get('model') or 'unknown'}, "
                   f"{mode.get('width')}x{mode.get('height')} at {mode.get('fps')} fps")
        if age is not None and stream.get("capturing") is False:
            # Frames came, and the stream let the camera go: it stopped
            # delivering, e.g. it was unplugged.
            frames = (f"none for {age} s. The camera stopped delivering; the next "
                      "snapshot or viewer looks for it again")
        elif age is not None:
            frames = f"{stream.get('fps')} fps measured, newest {age} s old"
        elif stream.get("capturing"):
            frames = "none. The camera is open and delivers no frames"
        else:
            # Not a fault: the stream opens the camera when a frame is
            # first asked for.
            frames = "none yet. The camera opens for the first snapshot or viewer"
        click.echo(f"  Frames: {frames}")
        access = stream.get("camera_access")
        if access in ("waiting", "denied", "restricted"):
            # macOS only: the stream's Python may not use the camera yet.
            hint = ("answer the camera dialog on the Mac" if access == "waiting" else
                    "allow it under System Settings > Privacy & Security > Camera")
            click.secho(f"  Camera access: {access}. macOS has not let the stream use "
                        f"the camera: {hint}", fg="yellow")
        click.echo(f"  View: {_view_line(stream)}")
        if isinstance(stream.get("region"), dict):
            click.echo(f"  Showing: {_span(stream['region'])} of the picture")
        if stream.get("mode_error"):
            click.secho(f"  {stream['mode_error']}", fg="yellow")
        full_res = stream.get("full_res")
        if full_res:
            click.echo(f"  Full resolution: {full_res['width']}x{full_res['height']} "
                       "(snapshot --full-res)")

    from ...output import emit
    emit(data, human)


@click.command(name="view")
@click.option("--box", help="Lager Box name or IP")
@click.option("--zoom", type=FINITE_FLOAT, help="Zoom level, 1 to 4")
@click.option("--zoom-by", type=FiniteFloatRange(min=0, min_open=True), metavar="FACTOR",
              help="Multiply the zoom: 2 zooms in to twice as close, 0.5 zooms out")
@click.option("--center", type=POINT,
              help="The point to put in the middle, as fractions of the picture "
                   "(0,0 is the top left, 1,1 the bottom right)")
@click.option("--pan", type=MOVE,
              help="Move the view, in widths and heights of what is on screen: "
                   "0.5,0 moves half a screen to the right")
@click.option("--region", type=REGION,
              help="Zoom and pan to show this part of the picture")
@click.option("--rotate", type=click.Choice(["0", "90", "180", "270"]),
              help="Turn the picture clockwise by this many degrees")
@click.option("--flip-h", type=click.Choice(["on", "off"]),
              help="Mirror the picture left to right, or stop")
@click.option("--flip-v", type=click.Choice(["on", "off"]),
              help="Mirror the picture top to bottom, or stop")
@click.option("--reset", is_flag=True, help="Go back to 1x and the middle of the picture")
@click.pass_context
def webcam_view(ctx, box, zoom, zoom_by, center, pan, region, rotate, flip_h, flip_v, reset):
    """
    Show or change the zoom, pan and orientation of a running stream

    With no options this prints the view. With options it changes the view in
    one step, for everybody who watches the stream, and the box keeps it for
    the net. To look at part of the picture and leave the stream as it is,
    use `snapshot --region`.

    A zoom outside 1 to 4, or a center too near an edge for the zoom, is
    moved to the nearest value that works, and the output names it as
    clamped. Any other bad value is an error, and nothing changes.
    """
    net_name = _require_net(ctx, "view", " --center 0.6,0.4 --zoom 4")
    # The box refuses these too, by the names of its own fields. Refused
    # here, the error names the options as typed.
    given = [name for name, value in (("--zoom", zoom), ("--zoom-by", zoom_by),
                                      ("--center", center), ("--pan", pan))
             if value is not None]
    if region is not None and given:
        raise click.UsageError(
            f"--region sets the zoom and the center. Do not give {' or '.join(given)} with it.")
    for a, b in (("--zoom", "--zoom-by"), ("--center", "--pan")):
        if a in given and b in given:
            raise click.UsageError(f"Give {a} or {b}, not both.")

    fields = {}
    for name, value in (("zoom", zoom), ("zoom_by", zoom_by)):
        if value is not None:
            fields[name] = value
    # on/off and not a --flip-h/--no-flip-h pair: the safety table reads a
    # False as an option that was left out, and would class "off" as a read.
    for name, value in (("flip_h", flip_h), ("flip_v", flip_v)):
        if value is not None:
            fields[name] = value == "on"
    if center is not None:
        fields["x"], fields["y"] = center
    if pan is not None:
        fields["dx"], fields["dy"] = pan
    if region is not None:
        fields["region"] = list(region)
    if rotate is not None:
        fields["rotate"] = int(rotate)
    if reset:
        fields["reset"] = True

    box_ip = _get_box_ip_address(ctx.parent, box)
    value = reply_object(_post_webcam(ctx, box_ip, net_name, "view", **fields),
                         "view", net_name)
    if value.get("zoom") is None:
        from ...errors import die
        die("the box sent no view for this net.")
    data = {"netname": net_name}
    data.update(value)
    data.setdefault("clamped", [])

    def human(_):
        click.echo(f"{net_name}: {_view_line(data)}")
        if isinstance(data.get("region"), dict):
            size = (f" ({data['width']}x{data['height']} pixels)"
                    if data.get("width") else "")
            click.echo(f"  Showing: {_span(data['region'])} of the picture{size}")
        if data["clamped"]:
            click.secho(f"  Clamped to the nearest value that works: "
                        f"{', '.join(data['clamped'])}", fg="yellow")

    from ...output import emit
    emit(data, human)


@click.command(name="stop")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def webcam_stop(ctx, box):
    """
    Stop webcam stream
    """
    # Get netname from parent context
    net_name = getattr(ctx.obj, "netname", None)
    if not net_name:
        raise click.UsageError(
            "NET_NAME required.\n\n"
            "Usage: lager webcam [NET_NAME] stop --box [BOX_NAME]\n"
            "Example: lager webcam webcam1 stop --box my-box"
        )

    # Use parent context for get_default_box to access the correct params
    box_ip = _get_box_ip_address(ctx.parent, box)

    if _json_mode():
        result = _run_webcam_command(ctx, box_ip, "stop", net_name)
        _emit_json({"netname": net_name, "stopped": bool(result.get("ok")),
                    "message": result.get("message")}, box_ip)
        return

    click.echo(f"Stopping webcam stream for net '{net_name}'...")

    result = _run_webcam_command(ctx, box_ip, "stop", net_name)

    if result.get("ok"):
        click.secho("Stream stopped successfully", fg="green")
    else:
        click.secho(result.get("message", "Stream not running"), fg="yellow")


@click.command(name="start-all")
@click.option("--box", help="Lager Box name or IP")
@click.option("--open", "open_browser", is_flag=True,
              help="Also open each started stream in your web browser")
@click.pass_context
def webcam_start_all(ctx, box, open_browser):
    """
    Start all webcam streams
    """
    # Use parent context for get_default_box to access the correct params
    box_ip = _get_box_ip_address(ctx.parent, box)

    if _json_mode():
        result = _run_webcam_command(ctx, box_ip, "start-all", None)
        results = result.get("results") or []
        if open_browser:
            gate = _gated_token(box_ip)
            for r in results:
                if r.get("success"):
                    _open_in_browser(_viewer_url(r['url'], gate), shown=False)
        label = box if box is not None else box_ip
        _emit_json({"results": results}, box_ip,
                   f"lager webcam start-all --open --box {label}")
        return

    click.echo(f"Starting all webcam streams on {box_ip}...")

    result = _run_webcam_command(ctx, box_ip, "start-all", None)

    if not result.get("results"):
        click.secho(result.get("message", "No webcam nets found"), fg="yellow")
        return

    label = box if box is not None else box_ip
    gate = _gated_token(box_ip)
    click.echo()
    success_count = len([r for r in result["results"] if r["success"]])
    click.secho(f"Started {success_count}/{len(result['results'])} webcam streams", fg="green")
    click.echo()

    # Print results for each webcam
    for r in result["results"]:
        net_name = r["net"]
        if r["success"]:
            status = "already running" if r.get("already_running") else "started"
            click.secho(f"  {net_name}: {status}", fg="green")
            click.secho(f"  {_display_url(r['url'], gate)}", fg="cyan")
        else:
            click.secho(f"  {net_name}: {r.get('error', 'failed')}", fg="red")

    withheld = _token_withheld(gate)
    if success_count and not (open_browser and withheld):
        opener = f"lager webcam start-all --open --box {label}"
        if (not _gated_link_note(gate, label, links=success_count, opener=opener)
                and not open_browser):
            click.echo("Open the URLs in your browser to view the live feeds.")
    if open_browser:
        for r in result["results"]:
            if r["success"]:
                _open_in_browser(_viewer_url(r['url'], gate), shown=not withheld)
    click.echo()
    click.echo(f"To stop all streams: lager webcam stop-all --box {label}")


@click.command(name="stop-all")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def webcam_stop_all(ctx, box):
    """
    Stop all webcam streams
    """
    # Use parent context for get_default_box to access the correct params
    box_ip = _get_box_ip_address(ctx.parent, box)

    if _json_mode():
        result = _run_webcam_command(ctx, box_ip, "stop-all", None)
        _emit_json({"results": result.get("results") or []}, box_ip)
        return

    click.echo(f"Stopping all webcam streams on {box_ip}...")

    result = _run_webcam_command(ctx, box_ip, "stop-all", None)

    if not result.get("results"):
        click.secho(result.get("message", "No webcam nets found"), fg="yellow")
        return

    click.echo()
    stopped_count = len([r for r in result["results"] if r.get("was_running")])
    click.secho(f"Stopped {stopped_count} webcam streams", fg="green")

    # Print results for each webcam
    for r in result["results"]:
        net_name = r["net"]
        if r.get("was_running"):
            click.secho(f"  {net_name}: stopped", fg="green")
        elif r["success"]:
            click.secho(f"  {net_name}: was not up", fg="yellow")
        else:
            click.secho(f"  {net_name}: {r.get('error', 'failed')}", fg="red")


# Add subcommands to the group
webcam.add_command(webcam_start)
webcam.add_command(webcam_snapshot)
webcam.add_command(webcam_record)
webcam.add_command(webcam_status)
webcam.add_command(webcam_view)
webcam.add_command(webcam_url)
webcam.add_command(webcam_stop)
webcam.add_command(webcam_start_all)
webcam.add_command(webcam_stop_all)
