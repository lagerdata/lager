# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager id`: which bench and which DUT a Box is connected to.

A Box's ID net holds two UIDs, one for the bench and one for the DUT. What
they mean is in the project's repository; the Box only keeps them.

    lager id                      show the two UIDs
    lager id new                  make a new UID
    lager id set --dut UID        change the DUT UID (e.g. after a board swap)
    lager id add --source virtual add the ID net
"""
from __future__ import annotations

import secrets

import click

from ...core.net_helpers import NET_HTTP_PORT, resolve_box_locked
from ...output import json_flag_default

UID_BYTES = 6  # 12 hex characters; the Box checks the same length
_UID_HEX = UID_BYTES * 2
SOURCES = ("virtual",)  # eeprom and usb come later
_TIMEOUT_S = 30


def new_uid() -> str:
    return secrets.token_hex(UID_BYTES)


def _check_uid(value: str, option: str):
    """A UID in canonical form, None for 'none', or a usage error."""
    text = value.strip().lower()
    if text == "none":
        return None
    if len(text) != _UID_HEX or any(c not in "0123456789abcdef" for c in text):
        raise click.BadParameter(
            f"'{value}' is not a UID: a UID is {_UID_HEX} hex characters, as "
            f"`lager id new` makes. Use 'none' to clear it.", param_hint=option)
    return text


def _request(ctx: click.Context, box: str, method: str, path: str, body=None) -> dict:
    """One request to the Box's :9000 API; every failure ends in die()."""
    import requests
    from ...box_storage import _check_gateway
    from ...core.net_helpers import box_request_failure
    from ...errors import die
    from ...gateway_auth import auth_headers_for_box
    from ... import exit_codes

    url = f"http://{box}:{NET_HTTP_PORT}{path}"
    try:
        resp = requests.request(method, url, json=body, timeout=_TIMEOUT_S,
                                headers=auth_headers_for_box(box))
        resp = _check_gateway(resp, box)
    except (requests.ConnectionError, requests.Timeout) as exc:
        problem, code = box_request_failure(box, exc, timeout=_TIMEOUT_S)
        die(problem, exit_code=code)
    except requests.RequestException as exc:
        die(f"Request to the box failed: {exc}", exit_code=exit_codes.UNREACHABLE)

    try:
        result = resp.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        if resp.status_code == 404:
            die("This box does not know about ID nets yet.",
                fixes=[f"Update the box: lager update --box {box}"],
                exit_code=exit_codes.NOT_SUPPORTED)
        die(f"The box returned an unexpected response (HTTP {resp.status_code}).")
    if 200 <= resp.status_code < 300:
        return result

    from ...agent.policy import die_if_refused, is_refusal_reason, policy_denied_error
    if resp.status_code == 403 and is_refusal_reason(result.get("reason")):
        policy_denied_error(result).die()  # exit 11, as for every policy refusal
    die_if_refused(result)
    code = result.get("code")
    message = str(result.get("error") or f"HTTP {resp.status_code}")
    fixes = []
    if code == "no_id_net":
        message = "This box has no ID net."
        fixes = [f"Add one: lager id add --source virtual --box {box}"]
    elif code == "several_id_nets":
        fixes = ["Delete all but one with `lager nets delete NAME id`."]
    die(message, fixes=fixes, details={"code": code} if code else None)


def _show(data: dict) -> None:
    click.echo(f"Bench: {data.get('bench') or '(not set)'}")
    click.echo(f"DUT:   {data.get('dut') or '(not set)'}")
    click.echo(f"From:  ID net '{data.get('net')}' ({data.get('source')})")


def _result(data: dict) -> dict:
    return {k: data.get(k) for k in ("net", "source", "bench", "dut")}


@click.group(name="id", invoke_without_command=True)
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
@click.pass_context
def id_(ctx: click.Context, box: str | None, as_json: bool) -> None:
    """
    Which bench and DUT a box is connected to.

    With no subcommand, shows the bench UID and DUT UID the box's ID net
    holds.
    """
    if ctx.invoked_subcommand is not None:
        return
    from ...output import emit
    resolved = resolve_box_locked(ctx, box, "id")
    data = _request(ctx, resolved, "GET", "/id")
    emit(_result(data), lambda d: _show(d), local_json=as_json)


@id_.command("new")
@click.option("--count", default=1, show_default=True, type=click.IntRange(1, 100),
              help="How many UIDs to make")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
def new_cmd(count: int, as_json: bool) -> None:
    """
    Make new random UIDs. Nothing is sent to a box.

    Give one to each bench type and each DUT type in the project's
    lager.yaml, then store them on a box with `lager id set`.
    """
    from ...output import emit
    uids = [new_uid() for _ in range(count)]
    emit({"uids": uids}, lambda d: click.echo("\n".join(d["uids"])), local_json=as_json)


@id_.command("set")
@click.option("--bench", "bench", default=None, metavar="UID",
              help="The bench UID, or 'none' to clear it")
@click.option("--dut", "dut", default=None, metavar="UID",
              help="The DUT UID, or 'none' to clear it")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
@click.pass_context
def set_cmd(ctx: click.Context, bench: str | None, dut: str | None, box: str | None,
            as_json: bool) -> None:
    """
    Store a bench UID, a DUT UID or both on the box's ID net.

    Run it after a board swap to record the new DUT. Under a bench policy it
    needs the 'flash' permission on the ID net.
    """
    from ...output import emit
    if bench is None and dut is None:
        raise click.UsageError("Give --bench UID, --dut UID or both.")
    body = {}
    if bench is not None:
        body["bench"] = _check_uid(bench, "--bench")
    if dut is not None:
        body["dut"] = _check_uid(dut, "--dut")
    resolved = resolve_box_locked(ctx, box or ctx.parent.params.get("box"), "id set")
    data = _request(ctx, resolved, "PUT", "/id", body)
    emit(_result(data), lambda d: _show(d), local_json=as_json)


@id_.command("add")
@click.option("--source", type=click.Choice(SOURCES), required=True,
              help="Where the UIDs are kept. virtual: on the net itself")
@click.option("--name", default="id", show_default=True, help="The ID net's name")
@click.option("--bench", "bench", default=None, metavar="UID", help="The bench UID")
@click.option("--dut", "dut", default=None, metavar="UID", help="The DUT UID")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def add_cmd(ctx: click.Context, source: str, name: str, bench: str | None,
            dut: str | None, box: str | None) -> None:
    """
    Add the box's ID net. A box has one.

    A virtual ID net keeps its UIDs on the box; it needs nothing plugged in.
    """
    from ...errors import die
    from .nets import _fetch_saved_nets, _save_net_http
    body = {}
    if bench is not None:
        body["bench"] = _check_uid(bench, "--bench")
    if dut is not None:
        body["dut"] = _check_uid(dut, "--dut")
    resolved = resolve_box_locked(ctx, box or ctx.parent.params.get("box"), "id add")
    existing = [n for n in _fetch_saved_nets(ctx, resolved) if n.get("role") == "id"]
    if existing:
        names = ", ".join(sorted(str(n.get("name")) for n in existing))
        die(f"This box already has an ID net ({names}).",
            fixes=["Change its UIDs with `lager id set`, or delete it first with "
                   "`lager nets delete NAME id`."])
    taken = [n for n in _fetch_saved_nets(ctx, resolved) if n.get("name") == name]
    if taken:
        die(f"A net named '{name}' already exists.", fixes=["Pick another --name."])
    _save_net_http(ctx, resolved, {
        "name": name, "role": "id", "instrument": "Virtual_ID",
        "params": {"source": source}})
    # The UIDs go through PUT /id, which checks the policy's flash permission.
    if body:
        _request(ctx, resolved, "PUT", "/id", body)
    click.secho(f"Added ID net '{name}' ({source}) on {resolved}.", fg="green")
