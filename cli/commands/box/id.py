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

import os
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


def _registry_options(f):
    f = click.option("--ref", default=None, metavar="REF",
                     help="Read lager.yaml from this branch, tag or commit instead of "
                          "the main branch")(f)
    f = click.option("--working-copy", is_flag=True,
                     help="Read lager.yaml as it is on disk, not from the main branch")(f)
    return f


def _load_registry(working_copy: bool, ref: str | None):
    """``(registry or None, note or None)``: never fails the command."""
    from ... import registry
    from ...errors import LagerError
    try:
        reg = registry.load(working_copy=working_copy, ref=ref)
    except LagerError as exc:
        return None, str(exc.problem)
    if reg is None:
        return None, ("No lager.yaml was found: run lager id inside the project's "
                      "repository to see what these UIDs stand for.")
    return reg, None


def _entry_json(entry, summary=None):
    if entry is None:
        return None
    out = {"uid": entry.uid, "path": entry.path, "rev": entry.rev}
    if summary is not None:
        out["summary"] = summary
    return out


def _explain(ctx, box: str, data: dict, reg, check_nets: bool) -> dict:
    """What the box's UIDs stand for in *reg*, and how its nets compare."""
    from ...errors import LagerError
    from ... import registry
    from . import bench_file as bf
    from .nets import _fetch_instruments, _fetch_saved_nets
    problems: list = []
    out = {"bench_entry": None, "dut_entry": None, "nets": None, "problems": problems}

    for uid, kind in ((data.get("bench"), "benches"), (data.get("dut"), "duts")):
        if not uid:
            continue
        mentioned = [p for p in reg.problems if uid in p]
        problems += mentioned
        entry = reg.lookup(uid, kind)
        if entry is not None or mentioned:
            continue
        other = reg.entries.get(uid)
        what = "bench" if kind == "benches" else "DUT"
        if other is not None:
            problems.append(f"The {what} UID {uid} is listed under {other.kind} in "
                            f"{reg.file}, not {kind}.")
        else:
            problems.append(f"The {what} UID {uid} is not in {reg.file} ({reg.source}). "
                            f"Add it under {kind}: with its folder and revision.")

    dut = reg.lookup(data.get("dut"), "duts")
    if dut is not None:
        if registry.commit_of(reg.root, dut.rev) is None:
            problems.append(f"The DUT's revision {dut.rev} is not in this repository.")
        out["dut_entry"] = _entry_json(dut)

    bench = reg.lookup(data.get("bench"), "benches")
    if bench is None:
        return out
    path = f"{bench.path}/bench.yaml"
    try:
        text = registry.read_at(reg.root, bench.rev, path).decode("utf-8")
        parsed = bf.load_text(text, f"{path} @ {bench.rev}", folder=bench.path)
    except FileNotFoundError:
        problems.append(f"{path} does not exist at {bench.rev}.")
        out["bench_entry"] = _entry_json(bench)
        return out
    except LagerError as exc:
        problems.append(str(exc.problem))
        out["bench_entry"] = _entry_json(bench)
        return out
    out["bench_entry"] = _entry_json(bench, parsed.summary)
    if not check_nets:
        return out

    def read_script(p):
        return registry.read_at(reg.root, bench.rev, p)
    scan = _fetch_instruments(ctx, box)
    resolved = bf.resolve(parsed, scan, read_file=read_script)
    problems += resolved.problems
    if resolved.problems:
        out["nets"] = {"defined": len(parsed.entries), "match": None}
        return out
    diff = bf.compare(resolved.records, _fetch_saved_nets(ctx, box), scan)
    out["nets"] = {
        "defined": len(parsed.entries), "match": len(diff.same),
        "missing": [r["name"] for r in diff.missing],
        "extra": [r.get("name") for r in diff.extra],
        "changed": [w["name"] for w, _h, _f in diff.changed],
    }
    return out


def _show_full(d: dict) -> None:
    bench, dut = d.get("bench_entry"), d.get("dut_entry")
    line = f"Bench:    {d.get('bench') or '(not set)'}"
    if bench:
        line += f" -> {bench['path']} @ {bench['rev']}"
    click.echo(line)
    line = f"DUT:      {d.get('dut') or '(not set)'}"
    if dut:
        line += f" -> {dut['path']} @ {dut['rev']}"
    click.echo(line)
    if bench and bench.get("summary"):
        click.echo(f"Summary:  {bench['summary']}")
    if d.get("registry"):
        click.echo(f"Registry: {d['registry']['source']}")
    nets = d.get("nets")
    if nets and nets.get("match") is not None:
        line = f"Nets:     {nets['defined']} defined, {nets['match']} match the box"
        click.echo(line)
        for key, label in (("missing", "not on the box"), ("changed", "differ"),
                           ("extra", "on the box, not in the bench file")):
            if nets.get(key):
                click.echo(f"          {label}: {', '.join(map(str, nets[key]))}")
        if nets["match"] != nets["defined"] or nets.get("extra"):
            click.echo("          `lager nets diff` shows the differences.")
    click.echo(f"From:     ID net '{d.get('net')}' ({d.get('source')})")
    if d.get("note"):
        click.echo(d["note"])
    for problem in d.get("problems") or []:
        click.secho(problem, fg="yellow")


@click.group(name="id", invoke_without_command=True)
@click.option("--box", help="Lager Box name or IP")
@_registry_options
@click.option("--no-nets", is_flag=True,
              help="Do not compare the bench file's nets with the box's")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
@click.pass_context
def id_(ctx: click.Context, box: str | None, working_copy: bool, ref: str | None,
        no_nets: bool, as_json: bool) -> None:
    """
    Which bench and DUT a box is connected to.

    With no subcommand, shows the bench UID and DUT UID on the box's ID net.
    Run inside the project's repository, it also looks them up in lager.yaml,
    read from the main branch as last fetched (or --working-copy, --ref),
    and shows each one's folder and pinned revision, the bench's summary,
    and whether the box's nets match the pinned bench file.
    """
    if ctx.invoked_subcommand is not None:
        return
    from ...output import emit
    resolved = resolve_box_locked(ctx, box, "id")
    data = _result(_request(ctx, resolved, "GET", "/id"))
    reg, note = _load_registry(working_copy, ref)
    data.update({"registry": None, "bench_entry": None, "dut_entry": None, "nets": None,
                 "problems": []})
    if note:
        data["note"] = note
    if reg is not None:
        data["registry"] = {"file": reg.file, "source": reg.source, "ref": reg.ref,
                            "commit": reg.commit}
        data.update(_explain(ctx, resolved, data, reg, check_nets=not no_nets))
    emit(data, _show_full, local_json=as_json)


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


@id_.command("check")
@_registry_options
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
def check_cmd(working_copy: bool, ref: str | None, as_json: bool) -> None:
    """
    Check the project's lager.yaml and the bench files it points to.

    For the repository's automated checks: every revision exists, every
    folder exists at its revision, every bench file is valid and names only
    scripts that exist, and no UID is listed twice. Altium files without a
    PDF export beside them are warned about. Needs no box. Exits 1 on any
    error.
    """
    from ... import registry
    from ...errors import die
    from ...output import emit, warn
    reg = registry.load(working_copy=working_copy, ref=ref)
    if reg is None:
        die("Not inside a git repository, so there is no lager.yaml to check.")
    result = registry.check(reg)
    for message in result.warnings:
        warn(message)
    if result.errors:
        die(f"{reg.file} ({reg.source}) has {len(result.errors)} problem(s):\n  "
            + "\n  ".join(result.errors), details={"errors": result.errors})
    emit({"file": reg.file, "source": reg.source, "entries": result.checked,
          "warnings": result.warnings},
         lambda d: click.secho(f"{d['file']} ({d['source']}): {d['entries']} entries "
                               f"OK.", fg="green"), local_json=as_json)


@id_.command("export")
@click.option("--uid", "uids", multiple=True, metavar="UID",
              help="Export this UID's folder; repeat for more. Default: the box's two")
@click.option("--to", "dest", default=None, type=click.Path(file_okay=False),
              help="Folder to write into (default: a new temporary folder)")
@_registry_options
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default,
              help="Print as JSON")
@click.pass_context
def export_cmd(ctx: click.Context, uids: tuple, dest: str | None, working_copy: bool,
               ref: str | None, box: str | None, as_json: bool) -> None:
    """
    Write the bench's and DUT's folders as they were at their pinned revisions.

    For handing an agent the files that match the hardware: the bench file,
    README and schematics, and the DUT's design files, at the revision
    lager.yaml pins, whatever branch is checked out. The working copy is not
    touched.
    """
    import tempfile
    from ... import registry
    from ...errors import die
    from ...output import emit
    reg = registry.load(working_copy=working_copy, ref=ref)
    if reg is None:
        die("No lager.yaml was found: run this inside the project's repository.")
    wanted = [u.strip().lower() for u in uids]
    if not wanted:
        resolved = resolve_box_locked(ctx, box or ctx.parent.params.get("box"), "id export")
        data = _request(ctx, resolved, "GET", "/id")
        wanted = [u for u in (data.get("bench"), data.get("dut")) if u]
        if not wanted:
            die("The box's ID net holds no UIDs.",
                fixes=["Store them with `lager id set`, or give --uid."])
    missing = [u for u in wanted if u not in reg.entries]
    if missing:
        die(f"Not in {reg.file} ({reg.source}): {', '.join(missing)}.")
    dest = dest or tempfile.mkdtemp(prefix="lager-id-")
    os.makedirs(dest, exist_ok=True)
    written = []
    for uid in wanted:
        entry = reg.entries[uid]
        if registry.commit_of(reg.root, entry.rev) is None:
            die(f"{entry.kind}.{uid}: revision {entry.rev} is not in this repository.",
                fixes=["Fetch it: git fetch --all --tags"])
        folder = registry.export_folder(reg.root, entry.rev, entry.path, dest)
        written.append({"uid": uid, "kind": entry.kind, "path": entry.path,
                        "rev": entry.rev, "folder": folder})
    emit({"to": dest, "exported": written},
         lambda d: [click.echo(f"{w['uid']} ({'bench' if w['kind'] == 'benches' else 'DUT'})"
                               f" {w['path']} @ {w['rev']} -> {w['folder']}")
                    for w in d["exported"]], local_json=as_json)
