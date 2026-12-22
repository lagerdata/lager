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
SOURCES = ("virtual", "eeprom", "usb")
# Adapters an EEPROM ID may use, and the wiring each must state. A copy of
# box/lager/nets/id_net.py EEPROM_ADAPTERS (test_id_cli.py keeps them equal).
EEPROM_ADAPTERS = {
    "LabJack_T7": ("sda_pin", "scl_pin"),
    "LabJack_U3": ("sda_pin", "scl_pin"),
    "FTDI_FT232H": (),
    "FTDI_FT2232H": ("interface",),
    "FTDI_FT4232H": ("interface",),
    "Aardvark": (),
}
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
    elif code == "blank":
        fixes = ["Write the UIDs: lager id set --bench UID --dut UID"]
    elif code in ("foreign", "corrupt", "unsupported") and "--force" not in message:
        fixes = ["Write new UIDs over it: lager id set --bench UID --dut UID --force"]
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
@click.option("--force", is_flag=True,
              help="Overwrite an EEPROM that holds something other than a Lager ID")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
@click.pass_context
def set_cmd(ctx: click.Context, bench: str | None, dut: str | None, force: bool,
            box: str | None, as_json: bool) -> None:
    """
    Store a bench UID, a DUT UID or both on the box's ID net.

    Run it after a board swap to record the new DUT. Under a bench policy it
    needs the 'flash' permission on the ID net.

    On an EEPROM, a UID you do not give is kept. An EEPROM that holds
    something other than a Lager ID is left alone unless --force is given;
    then a UID you do not give is cleared.
    """
    from ...output import emit
    if bench is None and dut is None:
        raise click.UsageError("Give --bench UID, --dut UID or both.")
    body = {}
    if bench is not None:
        body["bench"] = _check_uid(bench, "--bench")
    if dut is not None:
        body["dut"] = _check_uid(dut, "--dut")
    if force:
        body["force"] = True
    resolved = resolve_box_locked(ctx, box or ctx.parent.params.get("box"), "id set")
    data = _request(ctx, resolved, "PUT", "/id", body)
    emit(_result(data), lambda d: _show(d), local_json=as_json)


@id_.command("add")
@click.option("--source", type=click.Choice(SOURCES), required=True,
              help="Where the UIDs are kept: virtual (on the box), eeprom or usb (a stick)")
@click.option("--name", default="id", show_default=True, help="The ID net's name")
@click.option("--bench", "bench", default=None, metavar="UID", help="The bench UID")
@click.option("--dut", "dut", default=None, metavar="UID", help="The DUT UID")
@click.option("--adapter", default=None,
              help="eeprom: the I2C adapter the EEPROM is wired to, as `lager "
                   "instruments` names it (LabJack_T7, LabJack_U3, FTDI_FT232H, "
                   "FTDI_FT2232H, FTDI_FT4232H, Aardvark)")
@click.option("--adapter-address", default=None,
              help="eeprom: the adapter's address, when the box has two of that model")
@click.option("--sda", default=None, help="eeprom on a LabJack: the SDA pin (e.g. FIO5)")
@click.option("--scl", default=None, help="eeprom on a LabJack: the SCL pin (e.g. FIO4)")
@click.option("--interface", default=None, metavar="[A|B|C|D]",
              help="eeprom on an FT2232H or FT4232H: the FTDI channel")
@click.option("--chip-address", default=None,
              help="eeprom: the chip's I2C address, 0x50-0x57")
@click.option("--vid-pid", default=None, metavar="VID:PID",
              help="usb: the stick's USB vendor and product IDs, e.g. 0781:5567")
@click.option("--serial", default=None,
              help="usb: the stick's USB serial number, when the box has several "
                   "sticks of that model")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def add_cmd(ctx: click.Context, source: str, name: str, bench: str | None,
            dut: str | None, adapter: str | None, adapter_address: str | None,
            sda: str | None, scl: str | None, interface: str | None,
            chip_address: str | None, vid_pid: str | None, serial: str | None,
            box: str | None) -> None:
    """
    Add the box's ID net. A box has one.

    A virtual ID net keeps its UIDs on the box; it needs nothing plugged in.

    An eeprom ID net keeps them in a 24C02-class EEPROM. Its wiring is always
    stated, never guessed: the adapter, the chip address, and the SDA and SCL
    pins on a LabJack or the channel on an FT2232H or FT4232H. The EEPROM
    needs no i2c net, so a new box is set up in one step.

    A usb ID net keeps them in LAGERID.TXT on a FAT32 USB stick, found by its
    VID:PID (and serial). On a Linux box, let the box open the stick with
    `lager box-config udev add VID:PID --block` and `lager box-config apply`.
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
    eeprom_opts = [opt for opt, value in (("--adapter", adapter),
                                          ("--adapter-address", adapter_address),
                                          ("--sda", sda), ("--scl", scl),
                                          ("--interface", interface),
                                          ("--chip-address", chip_address)) if value]
    usb_opts = [opt for opt, value in (("--vid-pid", vid_pid), ("--serial", serial))
                if value]
    if source != "eeprom" and eeprom_opts:
        raise click.UsageError(f"{', '.join(eeprom_opts)} only apply to --source eeprom.")
    if source != "usb" and usb_opts:
        raise click.UsageError(f"{', '.join(usb_opts)} only apply to --source usb.")
    if source == "eeprom":
        record = _eeprom_record(ctx, resolved, name, adapter, adapter_address, sda, scl,
                                interface, chip_address)
    elif source == "usb":
        record = _usb_record(name, vid_pid, serial)
    else:
        record = {"name": name, "role": "id", "instrument": "Virtual_ID",
                  "params": {"source": source}}
    _save_net_http(ctx, resolved, record)
    # The UIDs go through PUT /id, which checks the policy's flash permission.
    if body:
        _request(ctx, resolved, "PUT", "/id", body)
    click.secho(f"Added ID net '{name}' ({source}) on {resolved}.", fg="green")
    if source == "usb":
        vp = f"{record['params']['vid']}:{record['params']['pid']}"
        click.echo(f"On a Linux box, let the box open the stick if you have not yet: "
                   f"lager box-config udev add {vp} --block --box {resolved}, then "
                   f"lager box-config apply --box {resolved}.")


def _eeprom_record(ctx, box, name, adapter, adapter_address, sda, scl, interface,
                   chip_address) -> dict:
    """The record of an eeprom ID net, checked against this box's instruments."""
    from ...errors import LagerError, die
    from .nets import (_fetch_instruments, _normalize_ftdi_interface,
                       _parse_labjack_pin, canonical_instrument)

    if not adapter:
        raise click.UsageError("--source eeprom needs --adapter (" +
                               ", ".join(EEPROM_ADAPTERS) + ").")
    wanted = canonical_instrument(adapter).lower()
    model = next((m for m in EEPROM_ADAPTERS
                  if canonical_instrument(m).lower() == wanted), None)
    if model is None:
        raise click.UsageError(f"--adapter {adapter} cannot reach an ID EEPROM. Use one "
                               f"of: {', '.join(EEPROM_ADAPTERS)}.")
    needs = EEPROM_ADAPTERS[model]
    missing = [opt for key, opt, value in (("sda_pin", "--sda", sda),
                                           ("scl_pin", "--scl", scl),
                                           ("interface", "--interface", interface))
               if key in needs and not value]
    if not chip_address:
        missing.append("--chip-address")
    if missing:
        raise click.UsageError(f"An EEPROM ID on {model} must state {', '.join(missing)}: "
                               f"Lager never guesses how the EEPROM is wired.")
    extra = [opt for key, opt, value in (("sda_pin", "--sda", sda),
                                         ("scl_pin", "--scl", scl),
                                         ("interface", "--interface", interface))
             if value and key not in needs]
    if extra:
        raise click.UsageError(f"{', '.join(extra)} do not apply to {model}.")
    try:
        chip = int(str(chip_address), 0)
    except ValueError:
        chip = -1
    if not 0x50 <= chip <= 0x57:
        raise click.BadParameter(f"'{chip_address}' is not a 24C02 address: use "
                                 f"0x50-0x57.", param_hint="--chip-address")

    params: dict = {"source": "eeprom", "adapter": model, "chip_address": chip}
    try:
        if sda:
            params["sda_pin"] = _parse_labjack_pin(sda, "SDA", model)
            params["scl_pin"] = _parse_labjack_pin(scl, "SCL", model)
            if params["sda_pin"] == params["scl_pin"]:
                raise click.UsageError("--sda and --scl must be different pins.")
        if interface:
            params["interface"] = _normalize_ftdi_interface(interface)
            if params["interface"] not in ("A", "B"):
                # C and D on an FT4232H have no MPSSE engine, so no I2C.
                raise click.UsageError(f"--interface {interface}: I2C runs on channel A "
                                       f"or B of an {model}.")
    except LagerError as exc:
        raise click.UsageError(exc.problem)

    scan = [d for d in _fetch_instruments(ctx, box)
            if canonical_instrument(d.get("name")).lower() == model.lower()]
    if adapter_address:
        scan = [d for d in scan if d.get("address") == adapter_address]
        if not scan:
            die(f"No {model} at {adapter_address} is connected to this box.",
                fixes=["`lager instruments` lists what is."])
    elif not scan:
        die(f"No {model} is connected to this box.",
            fixes=["`lager instruments` lists what is."])
    elif len(scan) > 1:
        listed = ", ".join(sorted(str(d.get("address")) for d in scan))
        die(f"This box has more than one {model} ({listed}).",
            fixes=["Give --adapter-address to pick the one the EEPROM is wired to."])
    return {"name": name, "role": "id", "instrument": "EEPROM_24C02",
            "address": scan[0].get("address"), "params": params}


def _usb_record(name, vid_pid, serial) -> dict:
    """The record of a usb ID net."""
    if not vid_pid:
        raise click.UsageError("--source usb needs --vid-pid VID:PID (see `lsusb` on "
                               "Linux or System Information on a Mac).")
    parts = vid_pid.lower().replace("0x", "").split(":")
    if (len(parts) != 2 or any(len(p) != 4 or any(c not in "0123456789abcdef" for c in p)
                               for p in parts)):
        raise click.BadParameter(f"'{vid_pid}' is not VID:PID (4 hex digits each, "
                                 f"e.g. 0781:5567).", param_hint="--vid-pid")
    params = {"source": "usb", "vid": parts[0], "pid": parts[1]}
    if serial:
        params["serial"] = serial.strip()
    address = f"usb-stick:{parts[0]}:{parts[1]}" + (f":{params['serial']}" if serial else "")
    return {"name": name, "role": "id", "instrument": "USB_Stick_ID", "address": address,
            "params": params}
