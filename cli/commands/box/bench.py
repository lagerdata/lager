# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
`lager bench` -- bench-wide actions on a Lager Box.

``lager bench safe`` puts every net that declares a safe state
(``lager nets set-safe-state``) into it now -- the same restore the box runs
after every ``lager python`` job.
"""
from __future__ import annotations

from typing import Optional

import click
import requests

from .config import _resolve_box
from ...box_storage import _check_gateway
from ...core.group_usage import LagerGroup
from ...gateway_auth import auth_headers_for_box


@click.group(
    name="bench",
    cls=LagerGroup,
    help="Put the bench into its safe state.",
)
def box_bench() -> None:
    pass


# --------------------------------------------------------------------------- #
# lager bench safe                                                            #
# --------------------------------------------------------------------------- #

# The box release that first serves GET|POST /bench/safe.
_FIRST_SAFE_STATE_VERSION = "0.72.0"

# The restore's own budget on the box is 20s; leave room for the request.
_SAFE_TIMEOUT_S = 45


def _safe_request(ctx: click.Context, box_ip: str, method: str, body=None) -> dict:
    """One round trip to /bench/safe. Exits on anything but a JSON object."""
    from ...errors import LagerError, connection_error, die
    from ... import exit_codes

    try:
        resp = requests.request(
            method, f"http://{box_ip}:9000/bench/safe",
            json=body, timeout=_SAFE_TIMEOUT_S,
            headers=auth_headers_for_box(box_ip),
        )
        resp = _check_gateway(resp, box_ip)
    except (requests.ConnectionError, requests.Timeout) as e:
        raise connection_error(e, host=box_ip)
    except requests.RequestException as e:
        raise LagerError(f"bench safe request to {box_ip} failed: {e}")

    if resp.status_code == 404:
        die(f"Box {box_ip} does not support safe states. It needs lager "
            f"{_FIRST_SAFE_STATE_VERSION} or later.",
            fixes=[f"lager update --box {box_ip}"], exit_code=exit_codes.NOT_SUPPORTED)
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code != 200 or not isinstance(data, dict):
        detail = (data or {}).get("error") if isinstance(data, dict) else (resp.text or "")[:500]
        raise LagerError(f"Box {box_ip} answered HTTP {resp.status_code} for bench safe.",
                         cause=detail or None)
    return data


def _render_plan(nets: list) -> None:
    click.echo("Nets that declare a safe state, in restore order:")
    for step in nets:
        click.echo(f"  {step.get('name')}  ({step.get('role')})  -> {step.get('target')}")


def _render_report(report: dict) -> None:
    nets = report.get("nets") or []
    if report.get("error"):
        click.secho(f"Restore failed: {report['error']}", fg="red", err=True)
    if not nets and not report.get("error"):
        click.echo("No net declares a safe state; nothing to restore.")
        return
    width = max([len(str(n.get("name"))) for n in nets] + [3])
    for n in nets:
        status = "PASS" if n.get("ok") else "FAIL"
        line = f"  {status}  {str(n.get('name')).ljust(width)}  {n.get('role')} -> {n.get('target')}"
        if n.get("ok"):
            click.secho(line, fg="green")
        else:
            click.secho(f"{line}: {n.get('error')}", fg="red")
    failed = sum(1 for n in nets if not n.get("ok"))
    if failed:
        click.secho(f"{failed} of {len(nets)} net(s) NOT in their safe state.", fg="red", err=True)
    else:
        click.secho(f"All {len(nets)} net(s) are in their safe state.", fg="green")


@box_bench.command(
    "safe",
    help="Put every net that declares a safe state into it now.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Apply without asking for confirmation.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Print the restore report as one JSON object.")
@click.pass_context
def safe_cmd(ctx: click.Context, box: Optional[str], yes: bool, as_json: bool) -> None:
    """
    Apply the safe state of every saved net that declares one -- the same
    restore the box runs after each `lager python` job. Declare a net's safe
    state with `lager nets set-safe-state`. Nets that declare none, and USB
    hub ports, are never touched.

    Exits 0 when every net was restored (or none declares a safe state), and 1
    when any net could not be.
    """
    from ...core.net_helpers import resolve_box_locked
    from ...output import confirm, emit, wants_json

    as_json = wants_json(as_json)
    box_ip = resolve_box_locked(ctx, box, "bench")

    plan = _safe_request(ctx, box_ip, "GET").get("nets") or []
    if not plan:
        emit({"ok": True, "reason": "cli", "job": None, "nets": [], "skipped": None,
              "error": None}, _render_report, local_json=as_json)
        return

    if not as_json:
        _render_plan(plan)
    confirm(f"Apply the safe state of {len(plan)} net(s) on {box_ip}?",
            yes=yes, default=False, err=as_json)

    report = _safe_request(ctx, box_ip, "POST", {"reason": "cli"})
    emit(report, _render_report, local_json=as_json)
    if not report.get("ok"):
        ctx.exit(1)
