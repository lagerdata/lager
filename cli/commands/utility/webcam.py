# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.commands.utility.webcam

Webcam streaming commands for viewing live camera feeds from box devices.

Migrated from cli/webcam/commands.py to cli/commands/utility/webcam.py.
"""

import base64
import re
import time
from datetime import datetime
from urllib.parse import quote

import click
from ...context import get_default_box, get_default_net
from ...core.net_group import NetGroupHelpMixin
from ...core.net_helpers import list_nets_by_role, post_net_command

# The box saves webcam nets with role "webcam" (NetType.from_role); the CLI
# historically filtered on "camera", so listing never matched anything.
WEBCAM_ROLE = "webcam"

# Timeout for webcam commands (seconds)
WEBCAM_TIMEOUT = 30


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
                 **extra) -> dict:
    """POST one webcam action to :9000/net/command and return the response."""
    return post_net_command(
        ctx, box_ip, net_name, action,
        role=WEBCAM_ROLE, quiet=True, http_timeout=WEBCAM_TIMEOUT,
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
        return _post_webcam(ctx, box_ip, net_name, action, **extra)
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
        value = result.get("value") or {}
        return {
            "ok": True,
            "url": value.get("url"),
            "port": value.get("port"),
            "already_running": value.get("already_running", False),
        }

    if action == "stop":
        result = _post_webcam(ctx, box_ip, net_name, "stop")
        value = result.get("value") or {}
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
    "lager webcam cam1 snapshot --box <BOX> --out frame.jpg",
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


@click.command(name="snapshot")
@click.option("--box", help="Lager Box name or IP")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, writable=True),
              help="Where to write the JPEG (default: <NET>-<timestamp>.jpg)")
@click.pass_context
def webcam_snapshot(ctx, box, out_path):
    """
    Save one frame from a running webcam stream as a JPEG.

    This is the right way for scripts and assistants to look at the bench:
    the frame comes back over the box's command endpoint, so nothing but
    that endpoint has to be reachable — the stream's own port is never
    dialled. The stream must already be running (``lager webcam NET start``).
    """
    net_name = getattr(ctx.obj, "netname", None)
    if not net_name:
        raise click.UsageError(
            "NET_NAME required.\n\n"
            "Usage: lager webcam [NET_NAME] snapshot --box [BOX_NAME] [--out FILE]\n"
            "Example: lager webcam webcam1 snapshot --box my-box --out frame.jpg"
        )

    box_ip = _get_box_ip_address(ctx.parent, box)
    result = _post_webcam(ctx, box_ip, net_name, "snapshot")
    value = result.get("value") or {}
    encoded = value.get("jpeg_base64")
    if not encoded:
        from ...errors import die
        die("the box returned no image data.",
            fixes=[f"lager webcam {net_name} start --box {box if box is not None else box_ip}"])
    data = base64.b64decode(encoded)

    if not out_path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = f"{net_name}-{stamp}.jpg"
    with open(out_path, "wb") as f:
        f.write(data)
    from ...output import echo_json, emit
    emit({"netname": net_name, "path": out_path, "bytes": len(data)},
         lambda _: click.echo(f"Saved {out_path} ({len(data)} bytes)"))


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
webcam.add_command(webcam_url)
webcam.add_command(webcam_stop)
webcam.add_command(webcam_start_all)
webcam.add_command(webcam_stop_all)
