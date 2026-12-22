# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
`lager box-config` — declarative per-box provisioning.

Reads/writes /etc/lager/box_config.json on the box (via the
in-container shim cli/impl/box_config.py) and ships an `apply` verb
that bounces the container to put the new config into effect.

Mirrors the shape of `lager nets`: same --box resolution, same shim
plumbing via run_python_internal, same JSON-on-stdout protocol.
"""
from __future__ import annotations

import ipaddress
import json
import subprocess
import time
from typing import Any, Optional

import click
from ...output import json_flag_default
import requests

from ...box_storage import explicit_box_option, get_box_ip
from ...context import get_default_box, get_impl_path
from ...core.group_usage import LagerGroup
from ...errors import LagerError, ssh_error
from ..development.python import run_python_internal_get_output
from . import _shim_verbs as verbs
from ._host_ops import apt_install, sysctl_apply, udev_apply
from ._mount_prep import ensure_host_path_owned, manual_fix_command
from ._pip_validation import is_direct_ref, validate_on_pypi
from ._start_script import (
    MANUAL_START_HINT,
    SKIPPED_BUILD_MARKER,
    start_box_command,
)
from ._ssh import default_ssh_runner, resolve_box_user

# How long we'll wait for the box's HTTP API to come up after start_box.sh
# returns 0. The container itself starts in ~3-5s on a healthy box; the
# generous cap covers slow boxes and pip-install steps that run inline.
_API_READY_DEADLINE_SECONDS = 30
_API_READY_POLL_INTERVAL_SECONDS = 1
_BOX_API_PORT = 5000


def _resolve_boxes(ctx: click.Context, box_opt: Optional[str]) -> list:
    """Resolve `--box` to a list of IPs. Comma-separated values fan out
    across boxes for the commands that support it (show / apply / status).
    A bare value behaves identically to `_resolve_box`."""
    if box_opt and "," in box_opt:
        names = [b.strip() for b in box_opt.split(",") if b.strip()]
        if not names:
            click.secho("Error: --box value is empty after splitting on commas.", fg="red", err=True)
            ctx.exit(1)
        return [_resolve_box(ctx, n) for n in names]
    return [_resolve_box(ctx, box_opt)]


def _resolve_box(ctx: click.Context, box_opt: Optional[str] = None) -> str:
    target_box = explicit_box_option(ctx, box_opt)

    if target_box is not None:
        local_ip = get_box_ip(target_box)
        if local_ip:
            return local_ip
        try:
            ipaddress.ip_address(target_box)
            return target_box
        except ValueError:
            from ...box_storage import box_not_found_error
            raise box_not_found_error(target_box)

    return get_default_box(ctx)


# The box-side shim, as source rather than a file. `cli/impl/box_config.py` is
# uploaded over HTTP by run_python_internal; this is the same four lines, piped
# to `python3 -` inside the container instead. The implementation it calls lives
# at /app/lager, baked into the image -- nothing is copied to the box.
_SHIM_SOURCE = (
    "import sys\n"
    "sys.path.insert(0, '/app/lager')\n"
    "from lager.box_config.box_config_cli import _cli\n"
    "_cli()\n"
)

# Long enough for a bounce-adjacent verb on a slow box, short enough that a
# genuinely dead box fails before the operator gives up. The HTTP path's own
# read timeout is 320s, but that budget covers `lager python` runs; box_config
# verbs are sub-second once they reach the shim.
_SSH_SHIM_TIMEOUT_SECONDS = 60


def _run_box_config_over_ssh(
    box_ip: str, *args: str, runner=None, timeout: int = _SSH_SHIM_TIMEOUT_SECONDS,
) -> str:
    """Run one box_config verb through SSH instead of the HTTP shim.

    The box's login user is in the `docker` group (verified on hardware), so
    this needs no sudo and no new sudoers grant. `docker exec -i lager python3 -`
    reads the shim from stdin, and `/etc/lager` is bind-mounted into the
    container, so the verb sees exactly the same config file the HTTP path does
    -- including the same flock, since `_cli()` takes it either way.

    Raises LagerError on transport failure so callers can treat it the same as
    the HTTP path failing.
    """
    import shlex

    run = runner or default_ssh_runner
    quoted = " ".join(shlex.quote(a) for a in args)
    rc, stdout, stderr = run(
        box_ip,
        f"docker exec -i lager python3 - {quoted}".strip(),
        stdin=_SHIM_SOURCE,
        timeout=timeout,
    )
    if rc != 0:
        raise LagerError(
            f"Cannot reach the box config shim over SSH on {box_ip}.",
            cause=(stderr or stdout or "no output").strip()[:400],
            fixes=[
                f"Check SSH works: ssh {resolve_box_user(box_ip)}@{box_ip}",
                "Check the container is up: docker ps --filter name=lager",
            ],
        )
    return stdout


def _run_box_config_py(
    ctx: click.Context, box: str, *args: str, allow_ssh_fallback: bool = False,
) -> str:
    """Run one box_config verb on the box, over HTTP.

    `allow_ssh_fallback` retries over SSH when the HTTP path cannot reach the
    box. It is opt-in per call rather than global: host networking can close
    :5000 to the CLI while the box is perfectly healthy, and the verbs needed to
    diagnose or undo that must still work. Verbs that are not part of getting a
    stranded box back keep the single transport, so a genuinely unreachable box
    still fails fast instead of paying an SSH timeout on every call.
    """
    try:
        output = run_python_internal_get_output(
            ctx,
            get_impl_path("box_config.py"),
            box,
            env=(),
            passenv=(),
            kill=False,
            download=(),
            allow_overwrite=False,
            signum="SIGTERM",
            timeout=30,
            detach=False,
            port=(),
            org=None,
            args=args,
        )
        return output.decode("utf-8") if isinstance(output, bytes) else output
    except SystemExit as e:
        if e.code != 0:
            raise
        return ""
    except LagerError:
        # What an unreachable box actually raises: DirectHTTPSession converts
        # requests' ConnectionError/Timeout into LagerError before it reaches
        # here, so this -- not a requests exception -- is the signature.
        if not allow_ssh_fallback:
            raise
        return _run_box_config_over_ssh(box, *args)


def _parse_response(raw: str, ctx: click.Context) -> Any:
    raw = (raw or "").strip()
    if not raw:
        click.secho("No response from box. Check connectivity with 'lager hello'.", fg="red", err=True)
        ctx.exit(1)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line:
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        click.secho(f"Failed to parse box response: {raw!r}", fg="red", err=True)
        ctx.exit(1)


def _show_config(ctx: click.Context, resolved: str, **kwargs) -> Optional[dict]:
    """The box's box_config.json as a dict, or None when the box has none.

    `show` sends the file as it is on disk, so a hand-edited file can hold
    valid JSON that is not an object (a list, a string, a number). Every
    caller reads it with `.get`, so say which file is wrong instead of
    ending with a traceback, and never treat it as empty: a command that
    writes the config would then replace the file without a word.
    """
    payload = _parse_response(_run_box_config_py(ctx, resolved, verbs.SHOW, **kwargs), ctx)
    if payload is None or isinstance(payload, dict):
        return payload
    from ...errors import die
    die(f"box_config.json on {resolved} is not a JSON object.",
        cause=f"/etc/lager/box_config.json holds a JSON {type(payload).__name__}.",
        fixes=["Fix the file on the box so it holds one JSON object",
               f"lager box-config init --box {resolved}"])


def _print_errors(errors: list[str]) -> None:
    for i, err in enumerate(errors, start=1):
        click.secho(f"  {i}. {err}", fg="red", err=True)


def _list_field(
    ctx: click.Context,
    box: Optional[str],
    *,
    key: str,
    empty_msg: str,
    formatter,
    as_json: bool,
) -> None:
    """Resolve box, fetch `show`, pluck `key`, print formatted entries.

    Shared by every `lager box-config <group> list` command. List-valued
    fields (mounts/volumes/pip_packages/...) iterate items; the one dict
    field (sysctl) iterates key/value pairs — the formatter takes a tuple
    in that case, mirroring the diff printer's convention.
    """
    resolved = _resolve_box(ctx, box)
    payload = _show_config(ctx, resolved) or {}
    items = payload.get(key)
    if items is None:
        items = {} if key == "sysctl" else []
    if as_json:
        from ...output import echo_json
        echo_json({key: items})
        return
    if not items:
        click.echo(empty_msg)
        return
    if isinstance(items, dict):
        for k, v in items.items():
            click.echo(formatter((k, v)))
    else:
        for item in items:
            click.echo(formatter(item))


@click.group(name="box-config", cls=LagerGroup, invoke_without_command=True, help="Manage declarative box provisioning")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def box_config(ctx: click.Context, box: Optional[str]) -> None:
    if ctx.invoked_subcommand is None:
        from ...output import errors_as_json
        ctx.invoke(show_cmd, box=box, as_json=errors_as_json())


@box_config.command("show", help="Print the current box_config.json.")
@click.option("--box", help="Lager Box name or IP (comma-separated for fanout)")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def show_cmd(
    ctx: click.Context,
    box: Optional[str],
    as_json: bool,
) -> None:
    from ...box_storage import get_box_name_by_ip

    targets = _resolve_boxes(ctx, box)
    if as_json and len(targets) > 1:
        out = {}
        for resolved in targets:
            out[resolved] = _show_config(ctx, resolved)
        click.echo(json.dumps(out, indent=2))
        return
    for i, resolved in enumerate(targets):
        payload = _show_config(ctx, resolved)
        if payload is None and as_json:
            from ...output import echo_json
            echo_json({"box": resolved, "config": None,
                  "message": "No box_config.json. Run `lager box-config init`."})
            continue
        if payload is None:
            if i > 0:
                click.echo()
            click.secho(
                f"No box_config.json on {resolved}. Run `lager box-config init`.",
                fg="yellow",
            )
            continue
        if as_json:
            click.echo(json.dumps(payload, indent=2))
            continue
        # Resolve a display label: prefer the box's stored name; fall back
        # to the resolved IP. The original --box arg might be "<BOX>,<BOX>";
        # we already split + resolved per-box.
        name = get_box_name_by_ip(resolved)
        label = name or resolved
        # clean/DRIFT marker: two extra shim round-trips, but ~50ms each
        # and high signal value. Skip the marker if either call returns
        # None (means we can't compute "clean" reliably).
        cur_hash = _parse_response(
            _run_box_config_py(ctx, resolved, verbs.HASH), ctx,
        ).get("hash")
        applied_hash = _parse_response(
            _run_box_config_py(ctx, resolved, verbs.APPLIED_HASH), ctx,
        ).get("hash")
        clean = None
        if cur_hash is not None:
            clean = cur_hash == applied_hash
        if i > 0:
            click.echo()
        _render_human(payload, box_label=label, clean_state=clean)


def _fmt_mount(m: dict) -> str:
    ro = " (ro)" if m.get("readonly") else ""
    return f"{m.get('host', '?')} -> {m.get('container', '?')}{ro}"


def _fmt_volume(v: dict) -> str:
    return f"{v.get('name', '?')} -> {v.get('container', '?')}"


def _fmt_udev(u: dict) -> str:
    tmc = " (usbtmc)" if u.get("usbtmc") else ""
    block = " (block device)" if u.get("block") else ""
    return f"{u.get('vid', '?')}:{u.get('pid', '?')} mode={u.get('mode', '0666')}{tmc}{block}"


# Fields grouped by where they take effect — host OS vs in-container.
# `show`'s human renderer iterates this for the two-section layout; the
# flat `_FIRST_CLASS_FIELDS` is derived for the diff renderer (which is
# field-agnostic). Order within each group matches typical operator
# scanning: package-managers first, then "what's mounted/configured."
_FIRST_CLASS_FIELDS_GROUPED = [
    ("Host", [
        ("apt_packages",   "Apt packages",          str),
        ("sysctl",         "Sysctl settings",       lambda kv: f"{kv[0]} = {kv[1]}"),
        ("udev_rules",     "Udev rules",            _fmt_udev),
        ("mounts",         "Mounts",                _fmt_mount),
    ]),
    ("Container", [
        ("volumes",        "Volumes",               _fmt_volume),
        ("env",            "Environment variables", lambda kv: f"{kv[0]}={kv[1]}"),
        ("pip_packages",   "Pip packages",          str),
        ("cargo_packages", "Cargo packages",        str),
        ("npm_packages",   "Npm packages",          str),
    ]),
]
_FIRST_CLASS_FIELDS = [field for _, fields in _FIRST_CLASS_FIELDS_GROUPED for field in fields]

# Mirrors box/lager/box_config/config.py's DEFAULT_NETWORK_MODE / NETWORK_MODES.
# The two ship in separate trees (cli/ vs box/) and cannot import each other, so
# test/unit/box/test_box_config_cli.py asserts they agree.
_DEFAULT_NETWORK_MODE = "lagernet"
NETWORK_MODES = ("lagernet", "host")
# Where the firewall consequences of host networking are explained.
# `network-mode show` prints only the mode, so warnings point here instead.
_NETWORK_MODE_DOCS_URL = (
    "https://docs.lagerdata.com/source/reference/cli/box-config#network-mode"
)

# Single-valued fields, deliberately NOT in _FIRST_CLASS_FIELDS_GROUPED: every
# entry there is a collection, which `show` formats per item and `status` counts
# with len(). Both are wrong for a plain string -- len("host") would report the
# box as having four of something. Keyed by the same group heading so `show`
# still renders them in place.
_SCALAR_FIELDS_GROUPED = {
    "Container": [
        ("network_mode", "Container network"),
    ],
}
_SCALAR_FIELDS = [f for fields in _SCALAR_FIELDS_GROUPED.values() for f in fields]
_SCALAR_DEFAULTS = {"network_mode": _DEFAULT_NETWORK_MODE}

_FIRST_CLASS_KEYS = frozenset(
    ["version"]
    + [f[0] for f in _FIRST_CLASS_FIELDS]
    + [f[0] for f in _SCALAR_FIELDS]
)


def _diff_list(cur: list, prev: list) -> dict:
    cur_set, prev_set = set(cur), set(prev)
    return {"added": sorted(cur_set - prev_set), "removed": sorted(prev_set - cur_set)}


def _diff_dict(cur: dict, prev: dict) -> dict:
    cur_keys, prev_keys = set(cur), set(prev)
    return {
        "added": {k: cur[k] for k in sorted(cur_keys - prev_keys)},
        "removed": {k: prev[k] for k in sorted(prev_keys - cur_keys)},
        "changed": {
            k: {"from": prev[k], "to": cur[k]}
            for k in sorted(cur_keys & prev_keys) if cur[k] != prev[k]
        },
    }


def _diff_keyed_list(cur: list, prev: list, *, key: str) -> dict:
    def _idx(items):
        return {m[key]: m for m in items if isinstance(m, dict) and isinstance(m.get(key), str)}

    cur_idx, prev_idx = _idx(cur), _idx(prev)
    added = sorted(set(cur_idx) - set(prev_idx))
    removed = sorted(set(prev_idx) - set(cur_idx))
    changed = sorted(k for k in set(cur_idx) & set(prev_idx) if cur_idx[k] != prev_idx[k])
    return {
        "added": [cur_idx[k] for k in added],
        "removed": [prev_idx[k] for k in removed],
        "changed": [{"from": prev_idx[k], "to": cur_idx[k]} for k in changed],
    }


def _diff_scalar(cur, prev, *, default=None) -> dict:
    """Diff one single-valued field.

    Absent means "the default" on both sides, not None: the box-side to_dict
    omits a scalar sitting at its default so adding the field does not perturb
    every deployed config's hash. Without this coercion, a box that never set
    the value would diff as `None -> host` on first use and `host -> None` on
    unset, neither of which names a real state.
    """
    cur = default if cur is None else cur
    prev = default if prev is None else prev
    if cur == prev:
        return {"added": [], "removed": [], "changed": []}
    return {"added": [], "removed": [], "changed": [{"from": prev, "to": cur}]}


def _compute_diff(current: dict, applied: Optional[dict]) -> dict:
    """Per-field diff of the current config against the last-applied snapshot.

    Mounts diff by container path (the validator's dedupe key) so an upsert
    is a single `changed` entry, not paired add+remove. Volumes by name.
    Env/sysctl as flat key→value dicts. Pip/apt/cargo/npm as sets of strings.
    Missing snapshot is treated as empty: everything in `current` is `added`.
    """
    prev = applied or {}
    return {
        "mounts":         _diff_keyed_list(current.get("mounts") or [],         prev.get("mounts") or [],         key="container"),
        "volumes":        _diff_keyed_list(current.get("volumes") or [],        prev.get("volumes") or [],        key="name"),
        "env":            _diff_dict     (current.get("env") or {},             prev.get("env") or {}),
        "sysctl":         _diff_dict     (current.get("sysctl") or {},          prev.get("sysctl") or {}),
        "pip_packages":   _diff_list     (current.get("pip_packages") or [],    prev.get("pip_packages") or []),
        "apt_packages":   _diff_list     (current.get("apt_packages") or [],    prev.get("apt_packages") or []),
        "cargo_packages": _diff_list     (current.get("cargo_packages") or [],  prev.get("cargo_packages") or []),
        "npm_packages":   _diff_list     (current.get("npm_packages") or [],    prev.get("npm_packages") or []),
        "udev_rules":     _diff_keyed_list(_udev_keyed(current),                _udev_keyed(prev),                key="_k"),
        "network_mode":   _diff_scalar    (current.get("network_mode"),          prev.get("network_mode"),
                                           default=_DEFAULT_NETWORK_MODE),
    }


def _udev_keyed(cfg: dict) -> list:
    """udev rules are keyed by (vid, pid) for diffing — inject a synthetic
    `_k` so the keyed-list differ (and _fmt_udev, which ignores it) can show
    an upsert as a single `changed` entry."""
    return [
        {**u, "_k": f"{u.get('vid')}:{u.get('pid')}"}
        for u in (cfg.get("udev_rules") or [])
        if isinstance(u, dict)
    ]


def _diff_is_empty(diff: dict) -> bool:
    return not any(any(parts.values()) for parts in diff.values())


def _print_diff_human(diff: dict) -> None:
    # Single source of truth: derive labels + formatters from the
    # grouped registry so renames don't have to land in two places.
    field_labels = {key: label for key, label, _ in _FIRST_CLASS_FIELDS}
    field_formatters = {key: fmt for key, _, fmt in _FIRST_CLASS_FIELDS}
    field_labels.update({key: label for key, label in _SCALAR_FIELDS})
    field_formatters.update({key: str for key, _ in _SCALAR_FIELDS})
    for field, parts in diff.items():
        added = parts.get("added") or []
        removed = parts.get("removed") or []
        changed = parts.get("changed") or []
        if not (added or removed or changed):
            continue
        fmt = field_formatters[field]
        click.secho(f"{field_labels[field]}:", bold=True)
        # dicts (env / sysctl): added/removed are dicts; iterate items.
        if isinstance(added, dict):
            for k, v in added.items():
                click.secho(f"  + {fmt((k, v))}", fg="green")
            for k, v in (removed or {}).items():
                click.secho(f"  - {fmt((k, v))}", fg="red")
            for k, c in (changed or {}).items():
                click.secho(f"  ~ {k}: {c['from']} -> {c['to']}", fg="yellow")
        else:
            for item in added:
                click.secho(f"  + {fmt(item)}", fg="green")
            for item in removed:
                click.secho(f"  - {fmt(item)}", fg="red")
            for c in changed:
                click.secho(f"  ~ {fmt(c['from'])} -> {fmt(c['to'])}", fg="yellow")
        click.echo()


def _render_human(
    payload: dict,
    *,
    box_label: Optional[str] = None,
    clean_state: Optional[bool] = None,
) -> None:
    """Pretty-print box_config in a nets-derived layout:
    - title with horizontal rule (matches nets's column-header `===` rule)
    - HOST and CONTAINER group headings, bold uppercase, underlined
    - within each group: bold section labels with `├── /└── ` branches
      under each (matches nets's `instrument [addr]` + branches shape)
    - empty sections still render with a `(none)` leaf so operators see
      what's available to add

    box_label: name/IP for the header (None → bare "Box config").
    clean_state: True → green "clean", False → yellow "DRIFT", None → omitted.
    """
    # Header — matches nets's listing intro (title + horizontal rule).
    header_left = f"Box config: {box_label}" if box_label else "Box config"
    status = None
    if clean_state is True:
        status = click.style("[Up To Date]", fg="green")
    elif clean_state is False:
        status = click.style("[Unapplied Changes!]", fg="yellow")
    header_line = f"{header_left}  {status}" if status else header_left
    click.secho(header_line, bold=True)
    import re as _re_local
    visible_len = len(_re_local.sub(r"\033\[[0-9;]*m", "", header_line))
    click.echo("─" * visible_len)

    # Linearize into blocks (group headers + sections), each separated by
    # a single blank line. Uniform spacing across the entire listing.
    blocks = []
    for group_label, sections in _FIRST_CLASS_FIELDS_GROUPED:
        blocks.append(("group", group_label))
        for key, label, fmt in sections:
            items = payload.get(key)
            if items is None:
                items = {} if key in ("env", "sysctl") else []
            blocks.append(("section", key, label, fmt, items))
        for key, label in _SCALAR_FIELDS_GROUPED.get(group_label, []):
            blocks.append(("scalar", key, label, payload.get(key)))

    # 2-space indent under group headers so section membership is visually
    # obvious. Group headers themselves sit flush-left.
    SECTION_INDENT = "  "
    for i, block in enumerate(blocks):
        click.echo()  # blank line before every block (including the first
                      # after the rule)
        if block[0] == "group":
            upper = block[1].upper()
            click.secho(upper, bold=True)
            click.echo("─" * len(upper))
        elif block[0] == "scalar":
            _, key, label, value = block
            click.secho(f"{SECTION_INDENT}{label}", bold=True)
            if value is None:
                value = f"{_SCALAR_DEFAULTS.get(key)} (default)"
            click.echo(f"{SECTION_INDENT}└── {value}")
        else:
            _, key, label, fmt, items = block
            click.secho(f"{SECTION_INDENT}{label}", bold=True)
            entries = _format_tree_entries(key, items, fmt) if items else ["(none)"]
            for ei, entry in enumerate(entries):
                is_last = ei == len(entries) - 1
                branch = "└── " if is_last else "├── "
                click.echo(f"{SECTION_INDENT}{branch}{entry}")

    extras = {k: v for k, v in payload.items() if k not in _FIRST_CLASS_KEYS}
    if extras:
        click.echo()
        click.secho("Extras (round-tripped, not yet applied)", bold=True)
        for k in extras:
            click.echo(f"  {k}")


def _format_tree_entries(key: str, items, fmt) -> list:
    """Format entries for one section into a list of strings with arrow /
    equals column alignment inside the section. Returned strings have no
    leading whitespace — `_render_human` prepends tree-prefix per entry."""
    if isinstance(items, dict):
        max_key = max((len(str(k)) for k in items), default=0)
        sep = " = "
        return [f"{str(k):<{max_key}}{sep}{v}" for k, v in items.items()]
    if key == "mounts":
        max_host = max(
            (len(m.get("host", "")) for m in items if isinstance(m, dict)),
            default=0,
        )
        out = []
        for m in items:
            if not isinstance(m, dict):
                out.append(str(m))
                continue
            host = m.get("host", "?")
            container = m.get("container", "?")
            ro = " (ro)" if m.get("readonly") else ""
            out.append(f"{host:<{max_host}} -> {container}{ro}")
        return out
    if key == "volumes":
        max_name = max(
            (len(v.get("name", "")) for v in items if isinstance(v, dict)),
            default=0,
        )
        out = []
        for v in items:
            if not isinstance(v, dict):
                out.append(str(v))
                continue
            name = v.get("name", "?")
            container = v.get("container", "?")
            out.append(f"{name:<{max_name}} -> {container}")
        return out
    return [fmt(item) for item in items]


@box_config.command("init", help="Create /etc/lager/box_config.json with defaults.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--force", is_flag=True, help="Overwrite if file already exists")
@click.pass_context
def init_cmd(ctx: click.Context, box: Optional[str], force: bool) -> None:
    resolved = _resolve_box(ctx, box)
    args = [verbs.INIT]
    if force:
        args.append("--force")
    raw = _run_box_config_py(ctx, resolved, *args)
    payload = _parse_response(raw, ctx)
    if payload.get("created"):
        click.secho(f"Created /etc/lager/box_config.json on {resolved}.", fg="green")
        imported = payload.get("imported") or []
        if imported:
            click.secho(
                f"Migrated {len(imported)} pip package(s) from /etc/lager/user_requirements.txt: "
                + ", ".join(imported),
                fg="green",
            )
            click.echo("Run `lager box-config apply` to (re)install them in the container.")
        skipped = payload.get("skipped") or []
        if skipped:
            click.secho(f"Skipped {len(skipped)} legacy package(s):", fg="yellow")
            for s in skipped:
                pkg = s.get("package") if isinstance(s, dict) else s
                reason = s.get("reason") if isinstance(s, dict) else "unknown"
                click.secho(f"  - {pkg!r}: {reason}", fg="yellow")
    else:
        click.secho(
            f"/etc/lager/box_config.json already exists on {resolved}. Use --force to overwrite.",
            fg="yellow",
        )


@box_config.command("validate", help="Validate the current box_config.json.")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def validate_cmd(ctx: click.Context, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.VALIDATE)
    payload = _parse_response(raw, ctx)
    from ...output import errors_as_json, emit
    if not payload.get("exists", True):
        emit({"exists": False, "valid": None}, lambda _: click.secho(
            f"No box_config.json on {resolved}; nothing to validate.", fg="yellow"))
        return
    if payload.get("ok"):
        emit({"exists": True, "valid": True},
             lambda _: click.secho("Config is valid.", fg="green"))
        return
    errors = payload.get("errors") or []
    if errors_as_json():
        from ...errors import die
        die("Config has errors.", cause="\n".join(str(e) for e in errors))
    click.secho("Config has errors:", fg="red", err=True)
    _print_errors(errors)
    ctx.exit(1)


_SINCE_RE = __import__("re").compile(r"^\s*(\d+)\s*([smhdw])\s*$")


def _parse_since(since_str: str):
    """Parse a relative time like `1h`, `30m`, `1d`, `2w` to a UTC cutoff
    datetime. Units: s=second, m=minute, h=hour, d=day, w=week."""
    import datetime as _dt
    m = _SINCE_RE.match(since_str)
    if not m:
        raise click.BadParameter(
            f"unsupported --since format: {since_str!r}; expected e.g. `30m`, `1h`, `2d`, `1w`.",
            param_hint="--since",
        )
    n = int(m.group(1))
    unit = m.group(2)
    secs = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit] * n
    try:
        return _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=secs)
    except OverflowError:
        # A duration reaching back past year 1 (e.g. `1000000d`) cannot be
        # represented; it covers every entry, so use the earliest datetime.
        return _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)


def _entry_timestamp(entry: dict):
    import datetime as _dt
    ts = entry.get("ts")
    if not isinstance(ts, str) or not ts:
        return None
    # fromisoformat in stdlib doesn't accept the literal `Z` suffix on
    # versions < 3.11; normalize it to a UTC offset so this works
    # consistently across boxes that may run different Python versions.
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    # An entry with no offset cannot be compared with the aware --since
    # cutoff (TypeError); box_config records UTC, so read it as UTC.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed


@box_config.command(
    "audit",
    help="Show recent box_config mutations recorded on the box.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option(
    "--tail", "tail_n", type=click.IntRange(min=0), default=20,
    help="Number of most-recent entries to fetch from the box (default 20; 0 for all).",
)
@click.option(
    "--since", "since",
    help="Show only entries newer than the given duration (e.g., `30m`, `1h`, `2d`, `1w`).",
)
@click.option(
    "--verb", "verb_filter",
    help="Show only entries matching this verb exactly (e.g., `apt-add`, `set-applied-hash`).",
)
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def audit_cmd(
    ctx: click.Context,
    box: Optional[str],
    tail_n: int,
    since: Optional[str],
    verb_filter: Optional[str],
    as_json: bool,
) -> None:
    # Parse --since first, so a bad value is a usage error before any box
    # traffic.
    cutoff = _parse_since(since) if since else None
    resolved = _resolve_box(ctx, box)
    # Fetch the tail from the box, then filter host-side. The audit log is
    # small enough that doing this client-side is cheaper than expanding
    # the shim's wire protocol for every new filter dimension.
    raw = _run_box_config_py(ctx, resolved, verbs.AUDIT_TAIL, str(tail_n))
    payload = _parse_response(raw, ctx)
    entries = payload.get("entries") if isinstance(payload, dict) else None
    # Skip anything that is not an entry object, as the other listings do.
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    if cutoff is not None:
        entries = [
            e for e in entries
            if (t := _entry_timestamp(e)) is not None and t >= cutoff
        ]
    if verb_filter:
        entries = [e for e in entries if e.get("verb") == verb_filter]
    if as_json:
        from ...output import echo_json
        echo_json({"entries": entries})
        return
    if not entries:
        click.echo("No audit entries." if not (since or verb_filter)
                   else "No matching audit entries.")
        return
    for e in entries:
        ts = e.get("ts", "?")
        verb = e.get("verb", "?")
        args = e.get("args", {})
        click.echo(f"{ts}  {verb:<18}  {json.dumps(args, separators=(',', ':'))}")


@box_config.command(
    "diff",
    help="Show pending changes vs. the last applied config.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def diff_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    resolved = _resolve_box(ctx, box)
    current = _show_config(ctx, resolved) or {}
    applied = _parse_response(_run_box_config_py(ctx, resolved, verbs.APPLIED_SHOW), ctx)
    # An applied snapshot that is not an object reads as no snapshot.
    if not isinstance(applied, dict):
        applied = None
    diff = _compute_diff(current, applied)
    if as_json:
        click.echo(json.dumps(diff, indent=2))
        return
    if _diff_is_empty(diff):
        click.echo("No pending changes since last apply.")
        return
    if applied is None:
        click.secho(
            "No applied snapshot on this box — showing the full current config "
            "as pending additions.",
            fg="blue",
        )
    _print_diff_human(diff)


@box_config.command("status", help="One-line summary of box config state.")
@click.option("--box", help="Lager Box name or IP (comma-separated for fanout)")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def status_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    """Quick health check: clean vs. drifted, field counts, last audit entry.

    Designed for `lager box-config status --box <BOX>,<BOX>,<BOX>` —
    one line of signal per box without needing to read full `show` output.
    """
    targets = _resolve_boxes(ctx, box)
    summaries = []
    for resolved in targets:
        summaries.append(_status_one(ctx, resolved))
    if as_json:
        out = summaries[0] if len(summaries) == 1 else summaries
        click.echo(json.dumps(out, indent=2))
        return
    for s in summaries:
        _print_status_human(s)


def _status_one(ctx: click.Context, resolved: str) -> dict:
    show = _show_config(ctx, resolved)
    if show is None:
        return {"box": resolved, "exists": False}
    cur_hash = _parse_response(_run_box_config_py(ctx, resolved, verbs.HASH), ctx).get("hash")
    applied_hash = _parse_response(_run_box_config_py(ctx, resolved, verbs.APPLIED_HASH), ctx).get("hash")
    audit = _parse_response(_run_box_config_py(ctx, resolved, verbs.AUDIT_TAIL, "1"), ctx) or {}
    entries = audit.get("entries", [])
    last = entries[0] if entries else None
    clean = bool(cur_hash) and cur_hash == applied_hash
    counts = {key: len(show.get(key) or []) for key, _, _ in _FIRST_CLASS_FIELDS}
    return {
        "box": resolved, "exists": True, "clean": clean,
        "current_hash": cur_hash, "applied_hash": applied_hash,
        "counts": counts, "last_change": last,
    }


def _print_status_human(s: dict) -> None:
    box = s["box"]
    if not s.get("exists"):
        click.echo(f"{box}: no box_config.json")
        return
    state = click.style("clean", fg="green") if s["clean"] else click.style("DRIFT", fg="yellow")
    click.echo(f"{box}: {state}")
    if not s["clean"]:
        click.echo(f"  run `lager box-config diff --box {box}` to see pending changes")
    nonzero = {k: n for k, n in s["counts"].items() if n}
    if nonzero:
        # Compact rendering: "2 mounts, 3 pip, 1 cargo"
        parts = []
        for key, n in nonzero.items():
            label = key.replace("_packages", "").replace("_", " ")
            parts.append(f"{n} {label}")
        click.echo(f"  field counts: {', '.join(parts)}")
    if s["last_change"]:
        ts = s["last_change"].get("ts", "?")
        verb = s["last_change"].get("verb", "?")
        click.echo(f"  last change: {ts} ({verb})")


@box_config.command("export", help="Write the box's config to a local JSON file.")
@click.argument("path", type=click.Path(dir_okay=False, writable=True))
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def export_cmd(ctx: click.Context, path: str, box: Optional[str]) -> None:
    """Save box_config.json from the box to a local file. Pair with
    `import` for gitops workflows — check the file into a repo, edit, then
    push back with `import`."""
    resolved = _resolve_box(ctx, box)
    payload = _show_config(ctx, resolved)
    if payload is None:
        from ...errors import die
        from ... import exit_codes
        die(f"No box_config.json on {resolved}.", exit_code=exit_codes.NOT_FOUND,
            fixes=[f"lager box-config init --box {box or resolved}"])
    body = json.dumps(payload, indent=2) + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    from ...output import emit
    emit({"path": path, "bytes": len(body), "box": resolved}, lambda _: click.secho(
        f"Wrote {path} ({len(body)} bytes from {resolved}).", fg="green"))


@box_config.command("import", help="Replace the box's config with a local JSON file.")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, readable=True))
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def import_cmd(ctx: click.Context, path: str, box: Optional[str], yes: bool) -> None:
    """Replace /etc/lager/box_config.json on the box with the local file's
    contents. The shim validates before writing; on validation failure the
    on-disk file is untouched."""
    resolved = _resolve_box(ctx, box)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    try:
        json.loads(content)  # local syntax check; better error before SSH round-trip
    except json.JSONDecodeError as e:
        click.secho(f"Invalid JSON in {path}: {e}", fg="red", err=True)
        ctx.exit(1)
    if not yes and not click.confirm(
        f"Replace box_config.json on {resolved} with {path}?", default=False,
    ):
        click.secho("Aborted.", fg="yellow")
        return
    response = _parse_response(
        _run_box_config_py(ctx, resolved, verbs.SET_RAW, content), ctx,
    )
    if not response.get("ok"):
        click.secho("Failed to import config:", fg="red", err=True)
        _print_errors(response.get("errors") or [response.get("error", "unknown error")])
        ctx.exit(1)
    click.secho(f"Imported {path} to {resolved}.", fg="green")
    click.echo("Run `lager box-config apply` to put the new config into effect.")


@box_config.command("edit", help="Open the box's config in $EDITOR for live editing.")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def edit_cmd(ctx: click.Context, box: Optional[str]) -> None:
    """Round-trip the config through $EDITOR. On save, the shim validates;
    on failure the user is re-prompted with errors and the editor is
    reopened so edits are not lost. Aborting the editor (or refusing to
    retry on errors) leaves the on-disk config unchanged.
    """
    import os
    import shlex
    import shutil
    import subprocess
    import tempfile

    resolved = _resolve_box(ctx, box)
    payload = _show_config(ctx, resolved) or {}
    # $EDITOR / $VISUAL win when set. Otherwise prefer nano (modeless, no
    # arcane modal commands required) when it's on PATH, falling back to
    # vi which is universally available on POSIX boxes.
    editor = (
        os.environ.get("EDITOR")
        or os.environ.get("VISUAL")
        or ("nano" if shutil.which("nano") else "vi")
    )
    # $EDITOR commonly carries flags (e.g. "subl -w", "code -w", "vim -p").
    # Split into argv so the flags aren't treated as part of the program name.
    editor_argv = shlex.split(editor)

    body = json.dumps(payload, indent=2) + "\n"
    fd, tmp_path = tempfile.mkstemp(suffix=".json", prefix="lager-box-config-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        original_body = body
        while True:
            rc = subprocess.call([*editor_argv, tmp_path])
            with open(tmp_path, "r", encoding="utf-8") as f:
                new_body = f.read()
            # Don't trust the editor's exit code — vim plugins, swap-file
            # warnings, and odd modal exits can return non-zero even when
            # :wq succeeded. The real signal is whether the file content
            # changed.
            if new_body == original_body:
                if rc != 0:
                    click.secho(
                        f"Editor exited with rc={rc} and no changes were saved.",
                        fg="yellow", err=True,
                    )
                else:
                    click.secho("No changes saved.", fg="yellow")
                ctx.exit(rc or 0)
            body = new_body
            try:
                json.loads(body)
            except json.JSONDecodeError as e:
                click.secho(f"Invalid JSON: {e}", fg="red", err=True)
                if not click.confirm("Re-open editor?", default=True):
                    click.secho("Aborted; on-disk config unchanged.", fg="yellow")
                    ctx.exit(1)
                continue
            response = _parse_response(
                _run_box_config_py(ctx, resolved, verbs.SET_RAW, body), ctx,
            )
            if response.get("ok"):
                click.secho(f"Saved on {resolved}.", fg="green")
                click.echo("Run `lager box-config apply` to put the new config into effect.")
                return
            click.secho("Config has errors:", fg="red", err=True)
            _print_errors(response.get("errors") or [])
            if not click.confirm("Re-open editor?", default=True):
                click.secho("Aborted; on-disk config unchanged.", fg="yellow")
                ctx.exit(1)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@box_config.command("copy", help="Copy a box's config to another box.")
@click.option("--from", "src", required=True, metavar="BOX",
              help="Source box name or IP")
@click.option("--to", "dst", required=True, metavar="BOX",
              help="Destination box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def copy_cmd(ctx: click.Context, src: str, dst: str, yes: bool) -> None:
    """Clone config from source to destination box. Useful for fleet
    bring-up: stand up one box, perfect its config, replicate to the rest.
    Does NOT copy applied-hash or the rollback snapshot — destination
    rebuilds those on its own next `apply`.
    """
    src_resolved = _resolve_box(ctx, src)
    dst_resolved = _resolve_box(ctx, dst)
    if src_resolved == dst_resolved:
        click.secho(
            f"Source and destination resolve to the same box ({src_resolved}); refusing.",
            fg="red", err=True,
        )
        ctx.exit(1)
    payload = _show_config(ctx, src_resolved)
    if payload is None:
        click.secho(f"No box_config.json on {src_resolved}.", fg="red", err=True)
        ctx.exit(1)
    if not yes and not click.confirm(
        f"Copy config from {src_resolved} to {dst_resolved} (overwrites destination)?",
        default=False,
    ):
        click.secho("Aborted.", fg="yellow")
        return
    body = json.dumps(payload)
    response = _parse_response(
        _run_box_config_py(ctx, dst_resolved, verbs.SET_RAW, body), ctx,
    )
    if not response.get("ok"):
        click.secho("Failed to copy config:", fg="red", err=True)
        _print_errors(response.get("errors") or [response.get("error", "unknown error")])
        ctx.exit(1)
    click.secho(
        f"Copied config from {src_resolved} to {dst_resolved}.", fg="green",
    )
    click.echo(f"Run `lager box-config apply --box {dst}` to put the new config into effect.")


@box_config.command(
    "repair",
    help="Restore box_config.json from the last applied snapshot and bounce.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def repair_cmd(ctx: click.Context, box: Optional[str], yes: bool) -> None:
    """Recover a box whose box_config.json is broken or whose container
    is wedged on a bad config.

    Does what `lager box-config apply`'s rollback path does automatically
    when a bounce fails — but exposed as a manual verb for situations
    that don't trigger automatic rollback:
    - Operator hand-edited /etc/lager/box_config.json into invalid JSON
      (bypassing `lager box-config edit`'s validation)
    - First-apply bounce failed AND there's no snapshot yet (rollback
      can't fire) — in that case this command also exits with no-snapshot
    - Container is up but the renderer soft-failed on a stale config and
      the operator wants to revert to last-known-good without an apply

    Uses SSH `sudo cp` (via the cp clause in the sudoers rule installed by
    `lager install`/`lager update`), so it works even when the in-container
    shim is unreachable.
    """
    resolved = _resolve_box(ctx, box)

    # Confirm snapshot exists before announcing repair.
    rc, _stdout, stderr = default_ssh_runner(
        resolved,
        "test -f /etc/lager/box_config.applied.json",
    )
    if rc == 255:
        # rc 255 is ssh's own failure — the test never ran, so "no
        # snapshot" would be a misdiagnosis.
        ssh_error(stderr, resolved, user=resolve_box_user(resolved)).die()
    if rc != 0:
        click.secho(
            f"No applied snapshot on {resolved}; cannot repair. This box has "
            "never had a successful `lager box-config apply`. Manual fix: ssh "
            "in, delete or hand-edit /etc/lager/box_config.json, then re-run "
            "`lager box-config init`.",
            fg="red", err=True,
        )
        ctx.exit(1)

    if not yes and not click.confirm(
        f"Restore /etc/lager/box_config.json from the applied snapshot on "
        f"{resolved} and bounce?",
        default=False,
    ):
        click.secho("Aborted.", fg="yellow")
        return

    rc, _stdout, stderr = default_ssh_runner(
        resolved,
        "sudo -n cp /etc/lager/box_config.applied.json /etc/lager/box_config.json",
    )
    if rc != 0:
        click.secho(
            f"Failed to restore snapshot: {(stderr or '').strip()}",
            fg="red", err=True,
        )
        # Specific hint for the most likely cause.
        if "password is required" in (stderr or "").lower() or "sudo:" in (stderr or "").lower():
            click.secho(
                "Hint: the box's sudoers rule can lack the cp clause. "
                "Run `lager update --box X` to upgrade the sudoers bootstrap, "
                "then retry repair.",
                fg="yellow", err=True,
            )
        ctx.exit(1)
    click.secho(f"Snapshot restored on {resolved}.", fg="green")

    if not _bounce_container(ctx, resolved):
        click.secho(
            f"Snapshot restored but container failed to start on {resolved}. "
            "SSH in and check `docker logs lager` and `docker ps -a`.",
            fg="red", err=True,
        )
        ctx.exit(1)

    if not _wait_for_box_api(resolved):
        click.secho(
            f"Container started but the box API didn't respond within "
            f"{_API_READY_DEADLINE_SECONDS}s. Check `lager hello --box {box or resolved}` "
            "and the container logs.",
            fg="yellow", err=True,
        )
        ctx.exit(1)

    click.secho(f"Repair complete on {resolved}.", fg="green", bold=True)


@box_config.command(
    "apply",
    help="Validate, then bounce the container so the new config takes effect.",
)
@click.option("--box", help="Lager Box name or IP (comma-separated for fanout)")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.option("--force", is_flag=True, help="Restart even if config hash is unchanged")
@click.option(
    "--skip-restart",
    is_flag=True,
    help="Validate and update applied-hash only; do not bounce the container",
)
@click.option(
    "--no-auto-prep",
    is_flag=True,
    help="Skip host-path re-verification before restart.",
)
@click.option(
    "--recursive-chown",
    is_flag=True,
    help=(
        "For any configured mount whose host path is wrong-owned and populated, "
        "recursively chown it to uid 33 (www-data)."
    ),
)
@click.option(
    "--skip-host-network-check",
    is_flag=True,
    help=(
        "Apply a switch to host networking even when the pre-flight reports "
        "it will make the box unreachable. Only for a box whose firewall this "
        "check cannot read, and only with another way in."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Validate and report pending changes, but make no SSH writes — no "
        "mount auto-prep, no apt/sysctl, no bounce. Useful to preview what "
        "`apply` does."
    ),
)
@click.pass_context
def apply_cmd(
    ctx: click.Context,
    box: Optional[str],
    yes: bool,
    force: bool,
    skip_restart: bool,
    no_auto_prep: bool,
    recursive_chown: bool,
    dry_run: bool,
    skip_host_network_check: bool,
) -> None:
    targets = _resolve_boxes(ctx, box)
    failed = []
    worst = _APPLY_OK
    for i, resolved in enumerate(targets):
        if len(targets) > 1:
            if i > 0:
                click.echo()
            click.secho(f"=== {resolved} ===", bold=True)
        rc = _apply_one(
            ctx, resolved,
            yes=yes, force=force, skip_restart=skip_restart,
            no_auto_prep=no_auto_prep, recursive_chown=recursive_chown,
            dry_run=dry_run, skip_host_network_check=skip_host_network_check,
        )
        if rc != _APPLY_OK:
            failed.append(resolved)
            # A hard failure outranks "up but not applied": across a fanout the
            # worst outcome is the one worth reporting.
            worst = _APPLY_FAILED if _APPLY_FAILED in (worst, rc) else rc
    if failed:
        if len(targets) > 1:
            click.secho(
                f"\nApply failed on {len(failed)}/{len(targets)} box(es): "
                + ", ".join(failed),
                fg="red", err=True,
            )
        ctx.exit(worst)


@box_config.command(
    "reset",
    help=(
        "Erase the box config to empty. Unlike `init`, this seeds nothing — "
        "use it to get a clean slate before a test run. Pass --apply to also "
        "restart the container so you get a fresh one in one command."
    ),
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.option("--apply", "do_apply", is_flag=True, help="Restart the container after erasing (fresh container).")
@click.pass_context
def reset_cmd(ctx: click.Context, box: Optional[str], yes: bool, do_apply: bool) -> None:
    resolved = _resolve_box(ctx, box)
    if not yes:
        suffix = " and restart the container" if do_apply else ""
        if not click.confirm(
            f"Erase the box config on {resolved} to empty{suffix}?",
            default=False,
        ):
            click.secho("Aborted.", fg="yellow")
            return
    raw = _run_box_config_py(ctx, resolved, verbs.RESET)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to reset box config:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    click.secho(f"Erased box config on {resolved} to empty.", fg="green")
    if do_apply:
        # force=True so the container always bounces into the fresh empty
        # config, even if it happened to already be empty.
        ctx.invoke(apply_cmd, box=box, yes=True, force=True)
    else:
        click.echo("Run `lager box-config apply` to restart the container on the empty config.")


@box_config.command(
    "restart",
    help=(
        "Restart the lager container without changing the config — a fresh "
        "container with the same config (useful for per-test isolation)."
    ),
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def restart_cmd(ctx: click.Context, box: Optional[str], yes: bool) -> None:
    resolved = _resolve_box(ctx, box)
    if not yes and not click.confirm(
        f"Restart the lager container on {resolved}?", default=True
    ):
        click.secho("Aborted.", fg="yellow")
        return
    bounce_rc = _bounce_container_rc(ctx, resolved)
    if bounce_rc == _BOUNCE_CONFIG_NOT_APPLIED:
        # The container did restart, so this is not a restart failure — but it
        # came up without the box config, which the operator needs to know.
        click.secho(
            f"The container restarted on {resolved}, but box_config.json was not "
            "applied to it (see the errors above). Repair the box with "
            "`lager update --box <BOX>`, then re-run.",
            fg="red", err=True,
        )
        ctx.exit(1)
    if bounce_rc != _BOUNCE_OK:
        click.secho(
            "Container restart failed. SSH into the box and run "
            f"{MANUAL_START_HINT} manually to inspect.",
            fg="red", err=True,
        )
        ctx.exit(1)
    if not _wait_for_box_api(resolved):
        click.secho(
            f"Container restarted but the box API didn't come up within "
            f"{_API_READY_DEADLINE_SECONDS}s. Check `lager hello` and the logs.",
            fg="yellow", err=True,
        )
        ctx.exit(1)
    click.secho(f"Restarted the lager container on {resolved}.", fg="green")


def _apply_one(
    ctx: click.Context,
    resolved: str,
    *,
    yes: bool,
    force: bool,
    skip_restart: bool,
    no_auto_prep: bool,
    recursive_chown: bool,
    dry_run: bool,
    skip_host_network_check: bool = False,
) -> int:
    """Apply box config to a single resolved box. Returns an exit code.

    _APPLY_OK / _APPLY_FAILED / _APPLY_CONFIG_NOT_APPLIED. The third exists
    because "the container is up but running the previous config" is neither
    success nor a failed bounce, and start_box.sh has always distinguished it
    -- the distinction just never escaped this function, so an operator could
    not tell it from any other failure by exit code.

    Returns a code (rather than ctx.exit) so the caller can iterate over
    multiple targets and continue past a failure on one box, reporting the
    aggregate at the end instead of bailing on the first error.
    """
    raw = _run_box_config_py(ctx, resolved, verbs.VALIDATE,
                                        allow_ssh_fallback=True)
    payload = _parse_response(raw, ctx)
    if not payload.get("exists", True):
        click.secho(
            f"No box_config.json on {resolved}. Run `lager box-config init` first.",
            fg="yellow",
        )
        return _APPLY_FAILED
    if not payload.get("ok"):
        click.secho("Refusing to apply: config has errors:", fg="red", err=True)
        _print_errors(payload.get("errors") or [])
        return _APPLY_FAILED

    raw = _run_box_config_py(ctx, resolved, verbs.HASH,
                                        allow_ssh_fallback=True)
    cur_hash = _parse_response(raw, ctx).get("hash")
    raw = _run_box_config_py(ctx, resolved, verbs.APPLIED_HASH,
                                        allow_ssh_fallback=True)
    applied_hash = _parse_response(raw, ctx).get("hash")

    unchanged = cur_hash and applied_hash and cur_hash == applied_hash

    if dry_run:
        # Read-only preview: no preflight (which mkdirs/chowns), no apt/sysctl,
        # no bounce, no set-applied-hash. Same `show`/`applied-show` round-trips
        # the `diff` command uses.
        current = _show_config(ctx, resolved, allow_ssh_fallback=True) or {}
        applied = _parse_response(_run_box_config_py(ctx, resolved, verbs.APPLIED_SHOW,
                                        allow_ssh_fallback=True), ctx)
        diff = _compute_diff(current, applied)
        if _diff_is_empty(diff):
            click.secho(
                "Config unchanged since last apply; apply changes nothing.",
                fg="green",
            )
            return _APPLY_OK
        click.secho(
            "Dry run — no changes made. apply performs:",
            bold=True,
        )
        _print_diff_human(diff)
        click.echo("Re-run without --dry-run to apply.")
        return _APPLY_OK

    if unchanged and not force:
        click.secho("Config unchanged since last apply; skipping restart.", fg="green")
        return _APPLY_OK

    if skip_restart:
        # Stamping a switch to host as applied without the restart would hand
        # it to the next container start unchecked: the renderer honors host
        # from any start once the applied snapshot records it. Only a real
        # apply, which checks reachability first, may make that switch.
        switch_show = _show_config(ctx, resolved, allow_ssh_fallback=True) or {}
        switch_applied = _parse_response(
            _run_box_config_py(ctx, resolved, verbs.APPLIED_SHOW,
                               allow_ssh_fallback=True), ctx)
        if _switches_to_host(switch_show, switch_applied):
            click.secho(
                "Refusing --skip-restart: this config switches the container to "
                "host networking. Recording it as applied without a restart lets "
                "the next container start make that switch with no "
                "reachability check. Run `lager box-config apply` without "
                "--skip-restart.",
                fg="red", err=True,
            )
            return _APPLY_FAILED
        # No mount pre-flight here: mounts only take effect at the container
        # restart this flag skips, and the eventual full apply re-checks them.
        _run_box_config_py(ctx, resolved, verbs.SET_APPLIED_HASH, cur_hash,
                           allow_ssh_fallback=True)
        click.secho("Config validated; restart skipped (--skip-restart).", fg="yellow")
        return _APPLY_OK

    # Host-side provisioning that has to happen BEFORE the container bounce:
    # apt packages may be needed by services the container talks to, and
    # sysctl values must be in place so first-packet routing works the
    # moment the container comes up.
    current_show = _show_config(ctx, resolved, allow_ssh_fallback=True) or {}
    applied_snapshot = _parse_response(
        _run_box_config_py(ctx, resolved, verbs.APPLIED_SHOW,
                                        allow_ssh_fallback=True), ctx
    )

    # Host networking is the one setting that can sever the route this command
    # is travelling on, so it is checked before anything mutates -- a refused
    # apply must be a true no-op. Only when the config is actually switching to
    # host; a box already on host has already paid this cost.
    if _switches_to_host(current_show, applied_snapshot):
        # With LAGER_DISABLE_UART_SERVICE set, start_box.sh does not publish
        # 9000 at all, so whatever is listening there is not Lager's and the
        # reason for protecting the port does not apply (#507).
        _ports = ((5000,) if _uart_service_disabled(current_show) else None)
        if not _preflight_host_networking(
                resolved, skip_check=skip_host_network_check, ports=_ports):
            return _APPLY_FAILED

    if not yes:
        # Show the operator what's about to change so they can confirm with
        # full context (no need to run `diff` separately first).
        diff = _compute_diff(current_show, applied_snapshot)
        if not _diff_is_empty(diff):
            click.echo()
            click.secho("Pending changes:", bold=True)
            _print_diff_human(diff)
        if not click.confirm(
            f"Apply box config and restart the lager container on {resolved}?",
            default=True,
        ):
            click.secho("Aborted.", fg="yellow")
            return _APPLY_FAILED
    if not _ensure_apt_packages(resolved, current_show, applied_snapshot):
        return _APPLY_FAILED
    if not _ensure_sysctl(resolved, current_show, applied_snapshot):
        return _APPLY_FAILED
    if not _ensure_udev_rules(resolved, current_show, applied_snapshot):
        return _APPLY_FAILED

    # Mount pre-flight runs AFTER the confirm prompt (no host mutation before
    # the operator says yes) and AFTER apt provisioning, so a mount whose host
    # path is installed by an apt package in this same apply (e.g.
    # /usr/bin/dfu-util from dfu-util) is seen as the file it is, instead of
    # being pre-empted by a `sudo mkdir -p` directory at that path.
    if not no_auto_prep:
        if not _preflight_mounts(ctx, resolved, recursive=recursive_chown):
            return _APPLY_FAILED

    # The one bounce allowed to make a pending switch to host: the reachability
    # check above has passed, or been overridden, by the time it runs.
    bounce_rc = _bounce_container_rc(ctx, resolved, confirm_network_switch=True)

    if bounce_rc == _BOUNCE_CONFIG_NOT_APPLIED:
        # The container is up, but the renderers couldn't write their output, so
        # it is running the OLD config. Don't roll back: the fault is in the
        # environment (almost always /etc/lager not writable by the box user),
        # not in the new config, so restoring the previous config and bouncing
        # again would fail in exactly the same way and buy nothing. Returning
        # False here is what matters — it skips SET_APPLIED_HASH below, so a
        # retry after the repair actually re-applies instead of reporting
        # "Config unchanged since last apply; skipping restart."
        click.secho(
            f"Box config was NOT applied on {resolved} (the container is up and "
            "running the previous config). The applied-hash was left unchanged, "
            "so `lager box-config apply` will retry this config once the box is "
            "repaired — typically with `lager update --box <BOX>`.",
            fg="red",
            err=True,
        )
        return _APPLY_CONFIG_NOT_APPLIED

    if bounce_rc != _BOUNCE_OK:
        # Bounce of the new config failed. The container may be down (start_box.sh
        # exits between `docker stop` and a successful `docker run` when, e.g.,
        # a mount entry is malformed). Try to restore the last applied snapshot
        # and bring the box back up on the previous good config.
        if _attempt_rollback(
            ctx, resolved,
            failed_config=current_show,
            previous_config=applied_snapshot,
        ):
            click.secho(
                "Rolled back to the previously applied config; the new config "
                "was rejected. The container is up on the previous config — fix "
                "/etc/lager/box_config.json and re-run `lager box-config apply`.",
                fg="yellow",
                err=True,
            )
        else:
            click.secho(
                "Container restart failed and rollback was not possible. The "
                "container can be down. SSH into the box, fix /etc/lager/box_config.json, "
                f"and run {MANUAL_START_HINT} manually.",
                fg="red",
                err=True,
            )
        return _APPLY_FAILED

    # Host networking is expected to close :5000 to the CLI, so ask the box
    # directly rather than polling a route this apply just removed.
    going_to_host = (current_show.get("network_mode") == "host")
    api_up, api_over_http = _confirm_box_api_up(resolved, prefer_ssh=going_to_host)
    if not api_up:
        click.secho(
            f"Container restarted but the box API did not answer within "
            f"{_API_READY_DEADLINE_SECONDS}s, either from here or from inside "
            "the container on the box; not updating applied-hash. The bounce "
            "succeeded, but next `apply` will re-bounce unnecessarily. Check "
            "`lager hello` and the container logs.",
            fg="yellow",
            err=True,
        )
        return _APPLY_FAILED
    if not api_over_http:
        # Up, but this machine cannot reach it. Say so plainly and keep going:
        # the bounce worked and the config applied, so withholding the
        # applied-hash would only guarantee a pointless re-bounce next time.
        click.secho(
            f"The box API on {resolved} is up (confirmed on the box) but is not "
            "reachable from here over HTTP. On host networking the host firewall "
            "governs the box's ports, where published ports bypassed it. Allow "
            "the interface you reach the box on (see "
            f"{_NETWORK_MODE_DOCS_URL}) or run `lager box-config network-mode "
            "unset` to go back.",
            fg="yellow",
            err=True,
        )

    # Post-bounce safety net. Catches the rare race where /etc/lager/box_config.json
    # was hand-edited between apply's pre-bounce read and start_box.sh's renderer
    # pass. We bounced into a container whose docker-args came from current_show;
    # if the on-disk file is different now, the container is up but the operator's
    # latest edits never landed.
    if not _post_apply_consistency_ok(ctx, resolved, expected=current_show, cur_hash=cur_hash):
        return _APPLY_FAILED

    _run_box_config_py(ctx, resolved, verbs.SET_APPLIED_HASH, cur_hash,
                       allow_ssh_fallback=True)
    click.secho(f"Applied box config on {resolved}.", fg="green")
    return _APPLY_OK


def _switches_to_host(current_show: dict, applied_snapshot: Optional[dict]) -> bool:
    """True when this config moves the container onto host networking from
    anything else. That is the one change that can cut the route `apply` is
    travelling on, so it alone needs the reachability check; a box already on
    host has paid that cost."""
    return (current_show.get("network_mode") == "host"
            and (applied_snapshot or {}).get("network_mode") != "host")


# Named for the flag that actually reaches it. Calling this `force` is what
# produced two user-facing messages naming `--force`, which is a different flag
# ("restart even if unchanged") and is not wired to this check at all.
def _uart_service_disabled(show: dict) -> bool:
    """Whether the box config frees port 9000 by turning off the UART service.

    The shell reads this key with a fixed truthiness rule -- lowercase `1`,
    `true` or `yes`, and nothing else -- in both `start_box.sh` and
    `start-services.sh`. The same rule applies here, so the CLI and the box
    cannot disagree about what the setting says.
    """
    raw = ((show or {}).get("env") or {}).get("LAGER_DISABLE_UART_SERVICE")
    return str(raw).strip().lower() in ("1", "true", "yes")


def _preflight_host_networking(resolved_box: str, *, skip_check: bool = False,
                               ports=None) -> bool:
    """Refuse an apply that would strand the box. True to proceed.

    Prints remediation rather than running it. Opening a Lager port to a LAN is
    a security posture decision that belongs to whoever owns box security, not
    to a side effect of enabling a Bluetooth feature.

    `ports` narrows what counts as a collision. The default pair exists to keep
    the box reachable, and 9000 is only Lager's while the UART service owns it.
    """
    from ._net_preflight import check, CONTROL_PLANE_PORTS

    result = check(resolved_box,
                   ports=CONTROL_PLANE_PORTS if ports is None else ports)
    if result.ok:
        # The substantive warning belongs here, not on `set`: this is the step
        # that actually changes the box, and it is the only point where we know
        # whether a firewall is running at all. Warning unconditionally one step
        # earlier is what let the operator read it, discount it, and proceed.
        if result.data.get("ufw_active"):
            click.secho(
                f"Note: {resolved_box} runs an active host firewall. On host "
                "networking it governs the box's ports, where published ports "
                f"bypassed it. Reachability on {result.iface or 'your interface'} "
                "was checked; other Lager ports were not.",
                fg="yellow", err=True)
        return True
    if skip_check:
        click.secho(
            "Proceeding with --skip-host-network-check despite host-networking "
            "pre-flight failures:", fg="yellow", err=True)
        for b in result.blockers:
            click.secho(f"  - {b}", fg="yellow", err=True)
        return True

    click.secho(
        f"Refusing to switch {resolved_box} to host networking:", fg="red", err=True)
    for b in result.blockers:
        click.secho(f"  - {b}", fg="red", err=True)
    if result.remediation:
        click.echo()
        click.secho("Run these on the box, then re-run apply:", bold=True, err=True)
        for cmd in result.remediation:
            click.echo(f"  {cmd}", err=True)
    if result.notes:
        click.echo()
        for note in result.notes:
            click.secho(f"  {note}", err=True)
    click.echo()
    click.secho(
        "Nothing was changed. To go back, run "
        "`lager box-config network-mode unset`. To override this check, re-run "
        "with --skip-host-network-check.",
        err=True)
    return False


def _post_apply_consistency_ok(
    ctx: click.Context,
    resolved_box: str,
    *,
    expected: dict,
    cur_hash: Optional[str],
) -> bool:
    """Re-validate and re-show after a successful bounce; warn loudly on drift.

    Two failure shapes:
      1. validate now reports errors — someone wrote a malformed JSON over the
         file mid-bounce. Don't update applied-hash; the on-disk file isn't a
         valid applied state.
      2. show differs from `expected` (the snapshot we bounced) — file was
         edited to a *valid* but different shape. The container is running
         the older content; warn and skip applied-hash so the next apply
         picks up the new edits.
    """
    post_validate = _parse_response(
        _run_box_config_py(ctx, resolved_box, verbs.VALIDATE,
                           allow_ssh_fallback=True), ctx,
    )
    if not post_validate.get("ok", True):
        click.secho(
            "Warning: box_config.json no longer validates (edited during apply?). "
            "The container runs the pre-edit version. Errors:",
            fg="yellow",
            err=True,
        )
        _print_errors(post_validate.get("errors") or [])
        click.secho(
            "Not updating applied-hash. Fix the file and re-run `lager box-config apply`.",
            fg="yellow",
            err=True,
        )
        return False

    post_show = _parse_response(
        _run_box_config_py(ctx, resolved_box, verbs.SHOW,
                           allow_ssh_fallback=True), ctx,
    ) or {}
    if post_show != expected:
        click.secho(
            "Warning: box_config.json was modified during apply. The container "
            "runs the snapshot captured at the start of apply. It does NOT "
            "have the latest on-disk changes. Re-run "
            "`lager box-config apply` to pick them up.",
            fg="yellow",
            err=True,
        )
        # Container is up on a valid (older) config — don't update applied-hash,
        # so the user's next apply re-bounces with the latest version.
        return False
    return True


def _ensure_apt_packages(
    resolved_box: str,
    current: dict,
    applied: Optional[dict],
) -> bool:
    """Install apt packages declared in current config. No-op when the field
    hasn't changed since the last applied snapshot — apt-get is fast for
    already-installed packages but the SSH round-trip is still ~seconds and
    re-running apply with no apt changes shouldn't pay that cost."""
    pkgs = current.get("apt_packages") or []
    prev = (applied or {}).get("apt_packages") or []
    if list(pkgs) == list(prev):
        if pkgs:
            click.secho(f"Apt packages unchanged ({len(pkgs)}); skipping install.", fg="blue")
        return True
    if not pkgs:
        # Field was emptied — we don't auto-uninstall. Apt packages tend to be
        # things customers want to keep around (tcpdump etc.) even when no
        # longer declared. Surface the no-op explicitly.
        click.secho(
            "apt_packages is empty; not uninstalling previously-declared "
            "packages (manual `sudo apt-get remove` if you need that).",
            fg="yellow",
        )
        return True
    click.echo(f"Installing apt packages on {resolved_box}: {', '.join(pkgs)}")
    result = apt_install(resolved_box, list(pkgs), user=resolve_box_user(resolved_box))
    if not result.ok:
        click.secho(f"apt install failed: {result.message}", fg="red", err=True)
        if result.manual_fix:
            click.echo(f"  Manual fix on the box: {result.manual_fix}", err=True)
        return False
    click.secho(result.message, fg="green")
    return True


def _ensure_sysctl(
    resolved_box: str,
    current: dict,
    applied: Optional[dict],
) -> bool:
    """Persist sysctl values declared in current config. No-op when unchanged."""
    sysctl = current.get("sysctl") or {}
    prev = (applied or {}).get("sysctl") or {}
    if dict(sysctl) == dict(prev):
        if sysctl:
            click.secho(f"Sysctl unchanged ({len(sysctl)}); skipping reload.", fg="blue")
        return True
    if sysctl:
        click.echo(f"Applying {len(sysctl)} sysctl key(s) on {resolved_box}...")
    else:
        click.echo(f"Clearing sysctl conf on {resolved_box}...")
    result = sysctl_apply(resolved_box, dict(sysctl), user=resolve_box_user(resolved_box))
    if not result.ok:
        click.secho(f"sysctl apply failed: {result.message}", fg="red", err=True)
        if result.manual_fix:
            click.echo(f"  Manual fix on the box: {result.manual_fix}", err=True)
        return False
    click.secho(result.message, fg="green")
    return True


def _ensure_udev_rules(
    resolved_box: str,
    current: dict,
    applied: Optional[dict],
) -> bool:
    """Install user udev rules on the box host and reload udev. No-op when the
    field is unchanged since the last applied snapshot — udevadm reload/trigger
    is cheap but the SSH round-trip isn't free."""
    rules = current.get("udev_rules") or []
    prev = (applied or {}).get("udev_rules") or []
    if list(rules) == list(prev):
        if rules:
            click.secho(f"Udev rules unchanged ({len(rules)}); skipping reload.", fg="blue")
        return True
    if rules:
        click.echo(f"Installing {len(rules)} udev rule(s) on {resolved_box}...")
    else:
        click.echo(f"Clearing user udev rules on {resolved_box}...")
    result = udev_apply(resolved_box, list(rules), user=resolve_box_user(resolved_box))
    if not result.ok:
        click.secho(f"udev apply failed: {result.message}", fg="red", err=True)
        if result.manual_fix:
            click.echo(f"  Manual fix on the box: {result.manual_fix}", err=True)
        return False
    click.secho(result.message, fg="green")
    return True


def _attempt_rollback(
    ctx: click.Context,
    resolved_box: str,
    *,
    failed_config: dict,
    previous_config: Optional[dict],
) -> bool:
    """Restore the last applied snapshot and re-bounce. Returns True iff the
    box is back up on the previous good config.

    Critical detail: when start_box.sh fails mid-bounce (typically because
    docker run rejected something — duplicate mount, malformed flag), the
    container is GONE — `docker stop && docker rm` ran successfully before
    the failed `docker run`. The in-container shim is therefore unreachable
    by HTTP. So this restore goes through direct SSH file ops against the
    box host, not through the shim's restore-applied verb.

    First-apply boxes have no snapshot to fall back to; in that case there's
    nothing we can do remotely and the user has to recover by hand.

    Also reverts host-side sysctl: the failed apply may have written values
    to /etc/sysctl.d/99-lager-box-config.conf that are still live on the
    kernel, and if one of those keys is what broke the bounce (broken
    routing, bad shmmax, ...) the rolled-back container will come up into
    the same broken host. apt_packages are NOT reverted because the apply
    path never auto-uninstalls — the failed apply may have *added* packages,
    which is harmless to leave in place.
    """
    # Confirm the snapshot exists before announcing rollback. test rc=0 iff
    # the snapshot file is present; if missing this is a first-apply box and
    # rollback isn't possible.
    rc, _stdout, stderr = default_ssh_runner(
        resolved_box,
        "test -f /etc/lager/box_config.applied.json",
    )
    if rc == 255:
        # Transport failure, not a missing snapshot. This helper returns
        # bool deep in the apply pipeline, so report and let the caller's
        # rollback-failed path run rather than dying here.
        click.secho(
            ssh_error(stderr, resolved_box, user=resolve_box_user(resolved_box)).format_message(),
            err=True,
        )
        return False
    if rc != 0:
        return False

    click.secho(
        "New config rejected; rolling back to last applied config and "
        "restarting...",
        fg="yellow",
        err=True,
    )
    # Atomic-ish restore via sudo cp. The shim's restore-applied verb uses
    # tmp+rename, but it's not reachable here (container down); the source
    # file is a previously-validated snapshot, so atomicity of the write is
    # the only loss versus the shim path. `sudo` is needed because
    # /etc/lager/box_config.json is owned by www-data (uid 33, the
    # container user) — lagerdata can't overwrite it without root.
    rc, _stdout, stderr = default_ssh_runner(
        resolved_box,
        "sudo -n cp /etc/lager/box_config.applied.json /etc/lager/box_config.json",
    )
    if rc != 0:
        click.secho(
            f"Failed to restore snapshot: {(stderr or '').strip()}",
            fg="red", err=True,
        )
        return False

    # Reverse-diff sysctl: previous values become "current", failed values
    # become "applied". When neither config touched sysctl this short-circuits
    # to a no-op inside _ensure_sysctl. A failure here is logged but doesn't
    # block the bounce — getting the box back up beats leaving it down.
    if not _ensure_sysctl(resolved_box, previous_config or {}, failed_config):
        click.secho(
            "Sysctl rollback failed; the host can still hold the failed "
            "config's kernel parameters. Inspect "
            "/etc/sysctl.d/99-lager-box-config.conf manually.",
            fg="yellow",
            err=True,
        )
    if not _bounce_container(ctx, resolved_box):
        return False
    # Don't gate the rollback message on API readiness — the bounce returning
    # 0 is a strong enough signal that docker run accepted the previous config.
    # If the API doesn't come up, that's a separate problem the user will see
    # via `lager hello`, not a rollback failure.
    return True


def _preflight_mounts(ctx: click.Context, resolved: str, *, recursive: bool) -> bool:
    """Re-verify each configured mount's host path before bouncing the container.

    Catches the case where a mount was added by editing /etc/lager/box_config.json
    directly (skipping `mount add`'s auto-prep). Returns False on any failure that
    should abort apply. An SSH transport failure is NOT one: could-not-verify is
    not verified-bad, so it warns and lets the apply proceed.
    """
    payload = _show_config(ctx, resolved) or {}
    mounts = payload.get("mounts") or []
    if not mounts:
        return True

    failed = False
    ssh_warned = False
    for m in mounts:
        host = m.get("host")
        container = m.get("container")
        if not isinstance(host, str):
            continue
        result = ensure_host_path_owned(
            resolved,
            host,
            readonly=bool(m.get("readonly")),
            recursive=recursive,
        )
        if result.ok:
            if result.action not in ("ok", "ok_readonly"):
                click.secho(f"Mount {host} -> {container}: {result.message}", fg="green")
            continue
        if result.action == "ssh_failed":
            ssh_warned = True
            click.secho(
                f"Mount {host} -> {container}: {result.message}",
                fg="yellow",
                err=True,
            )
            # Every remaining mount uses the same transport; don't pay a
            # failed auth round-trip (or a dead-box timeout) per mount.
            break
        failed = True
        click.secho(
            f"Mount {host} -> {container}: {result.message}",
            fg="red",
            err=True,
        )
        if result.manual_fix:
            click.echo(f"  Manual fix: {result.manual_fix}", err=True)

    if ssh_warned and not failed:
        click.secho(
            "Warning: the CLI did not verify mount host paths over SSH; continuing with "
            "apply. If the container fails to start, or a mounted path is absent "
            "or unwritable, fix SSH access to the box host (see above) and re-run "
            "`lager box-config apply`.",
            fg="yellow",
            err=True,
        )

    if failed:
        click.secho(
            "One or more mounts failed pre-flight; aborting before container restart. "
            "Use --recursive-chown to fix populated wrong-owner directories, or "
            "--no-auto-prep to skip the check.",
            fg="red",
            err=True,
        )
        return False
    return True


def _box_api_responding(box_ip: str, *, timeout: float = 2.0) -> bool:
    """Single probe of the box's Python execution service. True iff `/hello`
    returns 200 — a 404 means the server is up but the route is gone, which
    is still a regression we want to surface, not paper over. Transport
    failures (connection refused, timeout) return False so the caller can
    poll cheaply."""
    try:
        from ...gateway_auth import auth_headers_for_box
        from ...box_storage import check_gateway_status
        r = requests.get(f"http://{box_ip}:{_BOX_API_PORT}/hello", timeout=timeout,
                         headers=auth_headers_for_box(box_ip))
        # Non-raising gateway check: first contact with a gated box records
        # the mapping and retries with the stored token so the probe sees the
        # real /hello. A genuine denial reads as not-responding (False) —
        # this probe sits inside the apply/restart poll loop, which must not
        # abort mid-restart; the flow's own requests surface auth errors.
        r, _gate_verdict = check_gateway_status(r, box_ip)
        return r.status_code == 200
    except Exception:
        return False


def _wait_for_box_api(
    box_ip: str,
    *,
    deadline_seconds: float = _API_READY_DEADLINE_SECONDS,
    poll_interval: float = _API_READY_POLL_INTERVAL_SECONDS,
    sleeper=time.sleep,
    clock=time.monotonic,
    is_responding=None,
) -> bool:
    """Block until the box's API responds, or the deadline passes.

    `sleeper`, `clock`, and `is_responding` are injected so unit tests can
    drive the polling loop without real time or real HTTP. Production calls
    use the defaults.
    """
    probe = is_responding or _box_api_responding
    deadline = clock() + deadline_seconds
    while True:
        if probe(box_ip):
            return True
        if clock() >= deadline:
            return False
        sleeper(poll_interval)


def _box_api_responding_over_ssh(box_ip: str, *, runner=None, timeout: int = 15) -> bool:
    """Ask the box itself whether its API is up, on loopback, over SSH.

    `_box_api_responding` reaches :5000 across the network, which is exactly
    what host networking can close: moving the container off published ports
    removes the DNAT that had been bypassing ufw, so the firewall's deny rule
    starts applying to the CLI's own route while the container is perfectly
    healthy. That made `apply` report the API had never come up, skip the
    applied-hash, and leave every later `apply` re-bouncing the container.

    Asking on the box separates "the service is down" from "I cannot see it".
    Kept to the same 200-means-ready rule as the HTTP probe, deliberately: a
    404 still means a route regression worth surfacing, and this probe must not
    be the more forgiving of the two.

    Runs INSIDE the container rather than against the host's port. On a box
    fronted by a gateway, the host's :5000 belongs to the gateway, which answers
    an unauthenticated probe with a denial -- so a host-side loopback check
    reports a perfectly healthy container as down. Measured on a real box: the
    HTTP probe said up, a host-side loopback probe said down. Inside the
    container the address is the service itself in either network mode, which
    is also the question actually being asked after a bounce.
    """
    run = runner or default_ssh_runner
    probe = (
        "import sys, urllib.request\n"
        "try:\n"
        f"    r = urllib.request.urlopen('http://127.0.0.1:{_BOX_API_PORT}/hello', timeout=3)\n"
        "    sys.exit(0 if r.status == 200 else 1)\n"
        "except Exception:\n"
        "    sys.exit(1)\n"
    )
    try:
        rc, _stdout, _stderr = run(
            box_ip, "docker exec -i lager python3 -", stdin=probe, timeout=timeout)
    except Exception:
        return False
    return rc == 0


def _confirm_box_api_up(box_ip: str, *, prefer_ssh: bool = False, runner=None):
    """(up, reachable_over_http) after a bounce.

    `prefer_ssh` skips straight to the box-side probe for an apply that is
    switching the container to host networking. Polling HTTP first would burn
    the full deadline every time on exactly the configuration that is expected
    to close it.
    """
    # Poll, do not single-shot. The HTTP path gets the full deadline via
    # _wait_for_box_api; giving the box-side probe one attempt immediately after
    # the bounce measured the container while its Python service was still
    # starting, and reported a healthy box as dead. Same loop, same deadline,
    # different probe -- _wait_for_box_api already takes one.
    def _ssh_probe(ip):
        return _box_api_responding_over_ssh(ip, runner=runner)

    if prefer_ssh:
        if _wait_for_box_api(box_ip, is_responding=_ssh_probe):
            return True, _box_api_responding(box_ip)
        return False, False
    if _wait_for_box_api(box_ip):
        return True, True
    return _wait_for_box_api(box_ip, is_responding=_ssh_probe), False


_BOUNCE_TIMEOUT_SECONDS = 900

# start_box.sh exit codes we distinguish.
_BOUNCE_OK = 0
# The container is UP, but one or more box_config renderers failed, so the
# container is not running the config on disk. Typically /etc/lager is not
# writable by the box's login user (an older `lager install` left it owner-only),
# which is environmental: rolling back and re-bouncing would fail identically.
# Callers must not stamp the applied-hash, and must not roll back.
_BOUNCE_CONFIG_NOT_APPLIED = 3
# Anything else: the bounce failed and the container may be DOWN.
_BOUNCE_FAILED = 1

# What `apply` itself exits with. These mirror the bounce codes deliberately:
# start_box.sh already separated "up but not applied" from "bounce failed", and
# collapsing both into 1 threw that away at the process boundary.
_APPLY_OK = 0
_APPLY_FAILED = 1
_APPLY_CONFIG_NOT_APPLIED = 3


# Set on the start_box.sh that `apply` runs. The box-side renderer withholds a
# pending switch to host networking from any start that does not carry it, so
# `restart`, `repair`, a rollback bounce, `lager update` and `lager install` all
# keep the network the last successful apply recorded. Mirrors _CONFIRM_ENV in
# box/lager/box_config/render_docker_args.py; the two ship in separate trees,
# and test/unit/box/test_network_mode.py asserts they agree.
_NETWORK_SWITCH_CONFIRM_ENV = "LAGER_APPLY_NETWORK_SWITCH"


def _bounce_container_rc(
    ctx: click.Context, resolved_box: str, *, confirm_network_switch: bool = False,
) -> int:
    """Run start_box.sh on the box. Returns one of the _BOUNCE_* codes.

    `confirm_network_switch` lets this start make a pending switch to host
    networking. Only `apply` passes it, after its reachability check.
    """
    click.echo(f"Restarting lager container on {resolved_box} via SSH...")
    # Not a hardcoded `cd ~/box && ./start_box.sh`: on a box whose tracked tree
    # sits under ~/box/box, that path is an older copy (see _start_script).
    env = [(_NETWORK_SWITCH_CONFIRM_ENV, "1")] if confirm_network_switch else []
    # A bounce never changes what the image is built from, so the box skips
    # the rebuild when the image matches the tree (see skip_build_if_current).
    command = start_box_command(env, skip_build_when_current=True)
    try:
        rc, stdout, stderr = default_ssh_runner(
            resolved_box,
            command,
            timeout=_BOUNCE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        click.secho(
            f"SSH command timed out after {_BOUNCE_TIMEOUT_SECONDS // 60} minutes. "
            "start_box.sh can still run on the box (cargo build, etc.); "
            "re-run `lager box-config apply` once it finishes.",
            fg="red", err=True,
        )
        return _BOUNCE_FAILED
    except FileNotFoundError:
        click.secho("ssh not found on local machine.", fg="red", err=True)
        return _BOUNCE_FAILED

    if rc == _BOUNCE_CONFIG_NOT_APPLIED:
        # start_box.sh already printed why; relay its diagnosis rather than
        # inventing a vaguer one. Its output is captured, so without this the
        # operator sees nothing at all.
        for line in _render_error_lines(stdout, stderr):
            click.secho(f"  {line}", fg="red", err=True)
        return _BOUNCE_CONFIG_NOT_APPLIED

    if rc == 0:
        if SKIPPED_BUILD_MARKER in (stdout or ""):
            click.echo("  Image unchanged since the last install or update; "
                       "reused it without rebuilding.")
        # Say what the container-side package steps did. Only [ERROR] lines were
        # ever relayed, and only on rc 3, so a successful apply printed nothing
        # about pip/cargo/npm at all -- which made "installed three crates" and
        # "found no crates to install" look identical from here. That is what let
        # a silent no-op sit behind a success message.
        for line in _render_package_lines(stdout, stderr):
            click.echo(f"  {line}")

    return _BOUNCE_OK if rc == 0 else _BOUNCE_FAILED


_MAX_ERROR_CONTINUATION_LINES = 2

# What the container-side pip/cargo/npm steps print when they run or decline to.
# Matched by prefix rather than relayed wholesale: start_box.sh's transcript is
# hundreds of lines of docker and build output, and only these summarise what
# changed on the box.
_PACKAGE_SUMMARY_PREFIXES = (
    "Installing user ",
    "Installed/verified ",
    "No cargo crates to install",
    "No npm packages to install",
    "No pip packages to install",
    "Not publishing port 9000",
    "Not publishing port 8100",
    "[WARNING] LAGER_MCP_NO_PUBLISH has no effect",
)
_MAX_PACKAGE_LINES = 12


def _render_package_lines(stdout: Optional[str], stderr: Optional[str]) -> list:
    """The package-step summary lines from a successful start_box.sh run."""
    lines = []
    seen = set()
    for stream in (stdout, stderr):
        for raw in (stream or "").splitlines():
            stripped = raw.strip()
            if not stripped.startswith(_PACKAGE_SUMMARY_PREFIXES):
                continue
            if stripped in seen:
                continue
            seen.add(stripped)
            lines.append(stripped)
            if len(lines) >= _MAX_PACKAGE_LINES:
                return lines
    return lines


def _render_error_lines(stdout: Optional[str], stderr: Optional[str]) -> list:
    """The [ERROR] blocks start_box.sh emitted, for relaying to the operator.

    An [ERROR] line plus its indented continuation lines — that's the shape both
    start_box.sh and the renderers use, and the continuations carry the
    actionable part (which directory, which repair command).

    Bounded and de-duplicated on purpose. The renderers write to stderr, and so
    does pip, whose indented `WARNING: The script X is installed in ...` lines
    would otherwise be swept up as continuations of an unrelated earlier error.
    And all four renderers emit the same repair sentence, which is worth saying
    once, not four times.
    """
    lines = []
    for stream in (stdout, stderr):
        continuation = 0
        for raw in (stream or "").splitlines():
            stripped = raw.strip()
            if stripped.startswith("[ERROR]"):
                lines.append(stripped)
                continuation = _MAX_ERROR_CONTINUATION_LINES
            elif (
                continuation
                and stripped
                and raw.startswith((" ", "\t"))
                and not stripped.startswith("WARNING:")
            ):
                lines.append(stripped)
                continuation -= 1
            else:
                continuation = 0

    seen = set()
    unique = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            unique.append(line)
    return unique


def _bounce_container(ctx: click.Context, resolved_box: str) -> bool:
    """True iff the container came up.

    A config-render failure still leaves the container running, so it counts as
    up here. Only `apply` needs the finer distinction — it uses
    _bounce_container_rc directly so it can refuse to stamp the applied-hash.
    """
    return _bounce_container_rc(ctx, resolved_box) in (
        _BOUNCE_OK,
        _BOUNCE_CONFIG_NOT_APPLIED,
    )


@box_config.group("mount", help="Manage host-to-container bind mounts.")
def mount_group() -> None:
    pass


@mount_group.command("list", help="List configured mounts.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def mount_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="mounts", empty_msg="No mounts configured.",
        formatter=_fmt_mount, as_json=as_json,
    )


@mount_group.command("add", help="Add a host-to-container bind mount.")
@click.argument("host")
@click.argument("container")
@click.option("--readonly", is_flag=True, help="Mount as read-only")
@click.option("--box", help="Lager Box name or IP")
@click.option(
    "--no-auto-prep",
    is_flag=True,
    help="Skip the auto mkdir/chown of the host path. Use when the directory is provisioned externally.",
)
@click.option(
    "--recursive-chown",
    is_flag=True,
    help=(
        "If the host path already exists with the wrong owner and contains files, recursively "
        "chown it to uid 33 (www-data). Required to opt in to modifying existing contents."
    ),
)
@click.pass_context
def mount_add_cmd(
    ctx: click.Context,
    host: str,
    container: str,
    readonly: bool,
    box: Optional[str],
    no_auto_prep: bool,
    recursive_chown: bool,
) -> None:
    resolved = _resolve_box(ctx, box)

    # Run host-path prep BEFORE persisting to box_config.json. If the prep
    # fails (refused-populated, sudo not configured, etc.), the JSON stays
    # untouched and the user can re-run `mount add` after fixing the issue
    # rather than fight the duplicate-container validator on retry.
    prep_result = None
    if not no_auto_prep:
        prep_result = ensure_host_path_owned(
            resolved, host, readonly=readonly, recursive=recursive_chown,
        )
        if not prep_result.ok:
            if prep_result.action == "ssh_failed":
                # Could-not-verify is not verified-bad: persist the mount and
                # let apply's pre-flight re-check once SSH access is fixed.
                click.secho(f"Warning: {prep_result.message}", fg="yellow", err=True)
                click.secho(
                    "Adding the mount to box_config.json anyway; `lager box-config "
                    "apply` re-checks the host path before restarting the container.",
                    fg="yellow",
                )
            else:
                click.secho(
                    f"Host path prep failed for {host} -> {container}: {prep_result.message}",
                    fg="red",
                    err=True,
                )
                if prep_result.manual_fix:
                    click.echo("Manual fix (SSH into the box and run):", err=True)
                    click.echo(f"  {prep_result.manual_fix}", err=True)
                click.secho(
                    "Mount NOT added to box_config.json. Fix the host path and re-run.",
                    fg="yellow",
                    err=True,
                )
                ctx.exit(1)

    payload_json = json.dumps({"host": host, "container": container, "readonly": readonly})
    raw = _run_box_config_py(ctx, resolved, verbs.MOUNT_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add mount:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    click.secho(
        f"Added mount {host} -> {container}{' (ro)' if readonly else ''} on {resolved}.",
        fg="green",
    )

    if no_auto_prep:
        click.secho(
            f"Skipped host-path prep (--no-auto-prep). If {host} doesn't exist or isn't "
            f"writable by uid 33, run on the box: {manual_fix_command(host)}",
            fg="yellow",
        )
    elif prep_result.action != "ssh_failed":
        # ssh_failed already printed its warning above; don't restyle it green.
        if prep_result.action in ("ok", "ok_readonly"):
            click.echo(f"Host path: {prep_result.message}")
        else:
            click.secho(f"Host path: {prep_result.message}", fg="green")

    click.echo("Run `lager box-config apply` to restart the container.")


@mount_group.command("remove", help="Remove a bind mount by host+container path.")
@click.argument("host")
@click.argument("container")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def mount_remove_cmd(
    ctx: click.Context,
    host: str,
    container: str,
    yes: bool,
    box: Optional[str],
) -> None:
    resolved = _resolve_box(ctx, box)
    if not yes and not click.confirm(f"Remove mount {host} -> {container} on {resolved}?"):
        click.secho("Aborted.", fg="yellow")
        return
    raw = _run_box_config_py(ctx, resolved, verbs.MOUNT_REMOVE, host, container)
    payload = _parse_response(raw, ctx)
    if payload.get("removed"):
        click.secho(f"Removed mount {host} -> {container} on {resolved}.", fg="green")
        click.echo("Run `lager box-config apply` to restart the container.")
    else:
        click.secho(f"No matching mount on {resolved}.", fg="yellow")


@box_config.group("volume", help="Manage named docker volumes attached to the container.")
def volume_group() -> None:
    pass


@volume_group.command("list", help="List configured volumes.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def volume_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="volumes", empty_msg="No volumes configured.",
        formatter=_fmt_volume, as_json=as_json,
    )


@volume_group.command("add", help="Add a named docker volume.")
@click.argument("name")
@click.argument("container")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def volume_add_cmd(
    ctx: click.Context,
    name: str,
    container: str,
    box: Optional[str],
) -> None:
    resolved = _resolve_box(ctx, box)
    payload_json = json.dumps({"name": name, "container": container})
    raw = _run_box_config_py(ctx, resolved, verbs.VOLUME_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add volume:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    click.secho(f"Added volume {name} -> {container} on {resolved}.", fg="green")
    click.echo("Run `lager box-config apply` to restart the container.")


@volume_group.command("remove", help="Remove a named docker volume by name.")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def volume_remove_cmd(
    ctx: click.Context,
    name: str,
    yes: bool,
    box: Optional[str],
) -> None:
    resolved = _resolve_box(ctx, box)
    if not yes and not click.confirm(f"Remove volume {name} on {resolved}?"):
        click.secho("Aborted.", fg="yellow")
        return
    raw = _run_box_config_py(ctx, resolved, verbs.VOLUME_REMOVE, name)
    payload = _parse_response(raw, ctx)
    if payload.get("removed"):
        click.secho(f"Removed volume {name} on {resolved}.", fg="green")
        click.echo("Run `lager box-config apply` to restart the container.")
    else:
        click.secho(f"No volume named {name} on {resolved}.", fg="yellow")


@box_config.group("pip", help="Manage user-installed Python packages.")
def pip_group() -> None:
    pass


@pip_group.command("list", help="List user-installed pip packages.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def pip_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="pip_packages", empty_msg="No pip packages configured.",
        formatter=str, as_json=as_json,
    )


@pip_group.command("add", help="Add one or more pip packages to the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.option("--no-validate-pypi", is_flag=True, help="Skip PyPI existence check")
@click.pass_context
def pip_add_cmd(
    ctx: click.Context,
    packages: tuple,
    box: Optional[str],
    no_validate_pypi: bool,
) -> None:
    resolved = _resolve_box(ctx, box)

    if not no_validate_pypi:
        to_check = [p for p in packages if not is_direct_ref(p)]
        skipped_direct = [p for p in packages if is_direct_ref(p)]
        if to_check:
            click.secho("Validating packages on PyPI...", fg="blue")
            invalid, network_errors = validate_on_pypi(to_check)
            if invalid:
                click.secho("The following packages failed validation:", fg="red", err=True)
                for p, r in invalid:
                    click.secho(f"  - {p}: {r}", fg="red", err=True)
                click.secho(
                    "No changes made. Use --no-validate-pypi to skip the PyPI check.",
                    fg="yellow", err=True,
                )
                ctx.exit(1)
            if network_errors:
                click.secho("Some packages did not validate (network):", fg="yellow", err=True)
                for p, r in network_errors:
                    click.secho(f"  - {p}: {r}", fg="yellow", err=True)
                click.echo("Proceeding anyway; install will fail later if the package is bad.", err=True)
            click.secho("PyPI validation passed.", fg="green")
        if skipped_direct:
            click.echo(f"Skipped PyPI check for {len(skipped_direct)} direct reference(s).")

    payload_json = json.dumps({"packages": list(packages)})
    raw = _run_box_config_py(ctx, resolved, verbs.PIP_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add pip packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    added = payload.get("added") or list(packages)
    click.secho(f"Added {len(added)} pip package(s) on {resolved}: " + ", ".join(added), fg="green")
    click.echo("Run `lager box-config apply` to install them in the container.")


@pip_group.command("remove", help="Remove one or more pip packages from the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def pip_remove_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.PIP_REMOVE, *packages)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to remove pip packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} pip package(s): " + ", ".join(removed), fg="green")
        click.echo("Run `lager box-config apply` to update the running container.")
    else:
        click.secho("No matching pip packages were configured.", fg="yellow")


@pip_group.command(
    "import-legacy",
    help="Import packages from /etc/lager/user_requirements.txt into pip_packages.",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def pip_import_legacy_cmd(ctx: click.Context, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.PIP_IMPORT_LEGACY)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to import legacy pip packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    imported = payload.get("imported") or []
    skipped = payload.get("skipped") or []
    if imported:
        click.secho(f"Imported {len(imported)} package(s): " + ", ".join(imported), fg="green")
        click.echo("Run `lager box-config apply` to (re)install them.")
    else:
        click.secho("No new packages to import.", fg="yellow")
    if skipped:
        click.secho(f"Skipped {len(skipped)}:", fg="yellow")
        for s in skipped:
            pkg = s.get("package") if isinstance(s, dict) else s
            reason = s.get("reason") if isinstance(s, dict) else "unknown"
            click.secho(f"  - {pkg!r}: {reason}", fg="yellow")


# ---------------------------------------------------------------------------
# apt_packages: host-side Debian packages installed during `apply`
# ---------------------------------------------------------------------------

@box_config.group("apt", help="Manage host-side apt packages.")
def apt_group() -> None:
    pass


@apt_group.command("list", help="List configured apt packages.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def apt_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="apt_packages", empty_msg="No apt packages configured.",
        formatter=str, as_json=as_json,
    )


@apt_group.command("add", help="Add one or more apt packages to the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def apt_add_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    payload_json = json.dumps({"packages": list(packages)})
    raw = _run_box_config_py(ctx, resolved, verbs.APT_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add apt packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    added = payload.get("added") or list(packages)
    click.secho(f"Added {len(added)} apt package(s) on {resolved}: " + ", ".join(added), fg="green")
    click.echo("Run `lager box-config apply` to install them on the box host.")


@apt_group.command("remove", help="Remove one or more apt packages from the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def apt_remove_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.APT_REMOVE, *packages)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to remove apt packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} apt package(s): " + ", ".join(removed), fg="green")
        click.echo(
            "Run `lager box-config apply` to record the change. Note: existing "
            "installs are not auto-uninstalled."
        )
    else:
        click.secho("No matching apt packages were configured.", fg="yellow")


# ---------------------------------------------------------------------------
# udev: host-side USB device-permission rules (e.g. so dfu-util can open a
# device from inside the container). Applied to /etc/udev/rules.d on apply.
# ---------------------------------------------------------------------------

@box_config.group("udev", help="Manage host udev rules granting USB device access.")
def udev_group() -> None:
    pass


def _parse_vid_pid(ctx: click.Context, token: str) -> tuple:
    """Split a `VID:PID` token into normalized (vid, pid). Exits with a clear
    message on a malformed token rather than letting the box reject it."""
    if token.count(":") != 1:
        click.secho(
            f"Invalid device id {token!r}: expected VID:PID, e.g. 1209:0001.",
            fg="red", err=True,
        )
        ctx.exit(1)
    vid, pid = token.split(":", 1)
    norm = lambda s: s[2:].lower() if s.lower().startswith("0x") else s.lower()
    return norm(vid), norm(pid)


@udev_group.command("list", help="List configured udev rules.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def udev_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="udev_rules", empty_msg="No udev rules configured.",
        formatter=_fmt_udev, as_json=as_json,
    )


@udev_group.command(
    "add",
    help=(
        "Grant USB device access by VID:PID (4 hex digits each), e.g. "
        "`udev add 1209:0001`. Pass --usbtmc for SCPI/USBTMC instruments."
    ),
)
@click.argument("devices", nargs=-1, required=True)
@click.option("--mode", default="0660", show_default=True, help="Octal device-node permission mode.")
@click.option("--usbtmc", is_flag=True, help="Also emit the usbtmc driver-unbind rule (for PyVISA/SCPI).")
@click.option("--block", is_flag=True,
              help="Also grant the device's disk node: a USB stick holding an ID net's file.")
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def udev_add_cmd(
    ctx: click.Context, devices: tuple, mode: str, usbtmc: bool, block: bool,
    box: Optional[str]
) -> None:
    resolved = _resolve_box(ctx, box)
    rules = []
    for token in devices:
        vid, pid = _parse_vid_pid(ctx, token)
        rule = {"vid": vid, "pid": pid, "mode": mode, "usbtmc": usbtmc}
        if block:
            rule["block"] = True
        rules.append(rule)
    payload_json = json.dumps({"rules": rules})
    raw = _run_box_config_py(ctx, resolved, verbs.UDEV_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add udev rules:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    added = payload.get("added") or [f"{r['vid']}:{r['pid']}" for r in rules]
    click.secho(f"Added {len(added)} udev rule(s) on {resolved}: " + ", ".join(added), fg="green")
    click.echo("Run `lager box-config apply` to install them on the box host.")


@udev_group.command("remove", help="Remove udev rules by VID:PID.")
@click.argument("devices", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def udev_remove_cmd(ctx: click.Context, devices: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    tokens = [f"{vid}:{pid}" for vid, pid in (_parse_vid_pid(ctx, d) for d in devices)]
    raw = _run_box_config_py(ctx, resolved, verbs.UDEV_REMOVE, *tokens)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to remove udev rules:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} udev rule(s): " + ", ".join(removed), fg="green")
        click.echo("Run `lager box-config apply` to update udev on the box host.")
    else:
        click.secho("No matching udev rules were configured.", fg="yellow")


# ---------------------------------------------------------------------------
# sysctl: host-side kernel parameters persisted across reboot
# ---------------------------------------------------------------------------

@box_config.group("sysctl", help="Manage host sysctl values persisted across reboots.")
def sysctl_group() -> None:
    pass


@sysctl_group.command("list", help="List configured sysctl values.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def sysctl_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="sysctl", empty_msg="No sysctl values configured.",
        formatter=lambda kv: f"{kv[0]} = {kv[1]}", as_json=as_json,
    )


@sysctl_group.command(
    "set",
    help="Set one or more sysctl key=value pairs. Upsert; safe to re-run.",
)
@click.argument("entries", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def sysctl_set_cmd(ctx: click.Context, entries: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    parsed: dict = {}
    fmt_errors = []
    # The `key=value` split itself is host-side input parsing, not regex
    # validation — kept here because the shim takes a JSON object, not raw
    # `key=value` strings. The key-format check is shim-side.
    for entry in entries:
        if "=" not in entry:
            fmt_errors.append((entry, "expected key=value"))
            continue
        key, value = entry.split("=", 1)
        parsed[key] = value
    if fmt_errors:
        click.secho("Invalid sysctl entries:", fg="red", err=True)
        for e, r in fmt_errors:
            click.secho(f"  - {e!r}: {r}", fg="red", err=True)
        ctx.exit(1)

    payload_json = json.dumps({"entries": parsed})
    raw = _run_box_config_py(ctx, resolved, verbs.SYSCTL_SET, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to set sysctl values:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    set_keys = payload.get("set") or list(parsed.keys())
    click.secho(
        f"Set {len(set_keys)} sysctl key(s) on {resolved}: " + ", ".join(set_keys),
        fg="green",
    )
    click.echo("Run `lager box-config apply` to write /etc/sysctl.d/ and reload.")


@sysctl_group.command("unset", help="Remove one or more sysctl keys from the box config.")
@click.argument("keys", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def sysctl_unset_cmd(ctx: click.Context, keys: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.SYSCTL_UNSET, *keys)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to unset sysctl values:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} sysctl key(s): " + ", ".join(removed), fg="green")
        click.echo("Run `lager box-config apply` to update /etc/sysctl.d/ and reload.")
    else:
        click.secho("No matching sysctl keys were configured.", fg="yellow")


# ---------------------------------------------------------------------------
# env: container environment variables (passed via docker run --env)
# ---------------------------------------------------------------------------

@box_config.group("env", help="Manage container environment variables.")
def env_group() -> None:
    pass


@env_group.command("list", help="List configured env vars.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def env_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="env", empty_msg="No env vars configured.",
        formatter=lambda kv: f"{kv[0]}={kv[1]}", as_json=as_json,
    )


@env_group.command(
    "set",
    help="Set one or more env KEY=VALUE pairs. Upsert; safe to re-run.",
)
@click.argument("entries", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def env_set_cmd(ctx: click.Context, entries: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    parsed: dict = {}
    fmt_errors = []
    # `KEY=VALUE` input split is host-side because the shim takes a JSON
    # object, not raw entries. Value-format and key-format checks happen
    # shim-side via cfg.validate_env_key.
    for entry in entries:
        if "=" not in entry:
            fmt_errors.append((entry, "expected KEY=VALUE"))
            continue
        key, value = entry.split("=", 1)
        parsed[key] = value
    if fmt_errors:
        click.secho("Invalid env entries:", fg="red", err=True)
        for e, r in fmt_errors:
            click.secho(f"  - {e!r}: {r}", fg="red", err=True)
        ctx.exit(1)

    payload_json = json.dumps({"entries": parsed})
    raw = _run_box_config_py(ctx, resolved, verbs.ENV_SET, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to set env vars:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    set_keys = payload.get("set") or list(parsed.keys())
    click.secho(
        f"Set {len(set_keys)} env var(s) on {resolved}: " + ", ".join(set_keys),
        fg="green",
    )
    click.echo("Run `lager box-config apply` to put the new env vars into effect.")


@env_group.command("unset", help="Remove one or more env vars from the box config.")
@click.argument("keys", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def env_unset_cmd(ctx: click.Context, keys: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.ENV_UNSET, *keys)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to unset env vars:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} env var(s): " + ", ".join(removed), fg="green")
        click.echo("Run `lager box-config apply` to update the running container.")
    else:
        click.secho("No matching env vars were configured.", fg="yellow")


# ---------------------------------------------------------------------------
# network_mode: the docker network the box container runs on
# ---------------------------------------------------------------------------

def _network_mode_unsupported(payload: dict) -> bool:
    """True when the box's shim does not know the network-mode verbs.

    The dispatcher answers an unrecognised verb with a generic
    `unknown command: <verb>`, which is indistinguishable from a real failure
    to anyone reading the output. Boxes in the fleet span a wide version range,
    so this is the expected answer from most of them, not an edge case.
    """
    err = " ".join(
        str(e) for e in (payload.get("errors") or []) + [payload.get("error") or ""]
    )
    return "unknown command" in err and "network-mode" in err


@box_config.group(
    "network-mode",
    help="Manage the docker network the box container runs on.",
)
def network_mode_group() -> None:
    pass


@network_mode_group.command("show", help="Show the configured container network.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def network_mode_show_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    resolved = _resolve_box(ctx, box)
    # Deliberately the network-mode-show verb, not the generic `show`. `show`
    # predates this feature, so it answers byte-identically on a box that
    # understands the setting and one that does not -- both simply omit the key,
    # since the config stores nothing at the default. Anyone using this to
    # confirm a deploy landed would get a green on a box without it.
    payload = _parse_response(
        _run_box_config_py(ctx, resolved, verbs.NETWORK_MODE_SHOW,
                           allow_ssh_fallback=True), ctx)
    if _network_mode_unsupported(payload):
        if as_json:
            click.echo(json.dumps({
                "box": resolved, "network_mode": _DEFAULT_NETWORK_MODE,
                "explicit": False, "supported": False,
            }, indent=2))
        else:
            click.secho(
                f"{resolved}: {_DEFAULT_NETWORK_MODE} "
                "(this box predates the network-mode setting)", fg="yellow")
        return
    if not payload.get("ok"):
        click.secho("Failed to read the network mode:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    mode = payload.get("mode") or _DEFAULT_NETWORK_MODE
    explicit = bool(payload.get("explicit"))
    if as_json:
        click.echo(json.dumps({
            "box": resolved, "network_mode": mode, "explicit": explicit,
            "exists": bool(payload.get("exists")), "supported": True,
        }, indent=2))
        return
    suffix = "" if explicit else " (default)"
    click.echo(f"{resolved}: {mode}{suffix}")


@network_mode_group.command(
    "set",
    help="Set the container network. 'host' exposes the box's Bluetooth adapter "
         "(hci0) inside the container; 'lagernet' is the default.",
)
@click.argument("mode", type=click.Choice(list(NETWORK_MODES)))
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def network_mode_set_cmd(ctx: click.Context, mode: str, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    payload = _parse_response(
        _run_box_config_py(ctx, resolved, verbs.NETWORK_MODE_SET,
                           json.dumps({"mode": mode}), allow_ssh_fallback=True),
        ctx,
    )
    if not payload.get("ok"):
        if _network_mode_unsupported(payload):
            click.secho(
                f"{resolved} runs a lager that predates the network-mode setting. "
                "Run `lager update` on it first.", fg="red", err=True)
            ctx.exit(1)
        click.secho("Failed to set the network mode:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    click.secho(f"Container network set to {mode} on {resolved}", fg="green")
    if mode == "host":
        click.secho(
            "On host networking the container binds host ports directly and "
            "shares the host's bluetoothd. `apply` checks the box stays "
            "reachable before it switches, and refuses when it cannot.",
            fg="yellow")
    click.echo("Run `lager box-config apply` to restart the container on that network.")


@network_mode_group.command(
    "unset",
    help="Return the container network to the default (lagernet).",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def network_mode_unset_cmd(ctx: click.Context, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    payload = _parse_response(
        _run_box_config_py(ctx, resolved, verbs.NETWORK_MODE_UNSET,
                           allow_ssh_fallback=True), ctx)
    if not payload.get("ok"):
        if _network_mode_unsupported(payload):
            click.secho(
                f"{resolved} runs a lager that predates the network-mode setting. "
                "Run `lager update` on it first.", fg="red", err=True)
            ctx.exit(1)
        click.secho("Failed to unset the network mode:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    previous = payload.get("previous")
    if previous == _DEFAULT_NETWORK_MODE:
        click.secho(f"Container network was already {_DEFAULT_NETWORK_MODE}.", fg="yellow")
        return
    click.secho(
        f"Container network returned to {_DEFAULT_NETWORK_MODE} on {resolved}", fg="green")
    click.echo("Run `lager box-config apply` to restart the container on that network.")


# ---------------------------------------------------------------------------
# mcp-token: the optional bearer token on the box MCP server (port 8100)
#
# Not a box_config.json setting, on purpose. Whatever that file holds is printed
# by `show`, carried by `export` and `copy`, and written to the audit log by
# the verb that set it. The token is a file of its own on the box. `enable` and
# `rotate` print its value once, and no command reads it back.
# ---------------------------------------------------------------------------

_MCP_PORT = 8100

_MCP_TOKEN_STATES = {
    "enabled": ("enabled. MCP clients must send the token.", "green"),
    "disabled": ("disabled. The MCP server asks for no credential.", "yellow"),
    "unreadable": (
        "UNREADABLE. The token file exists, but the MCP server cannot read it, "
        "so it refuses every request.", "red"),
    "empty": (
        "EMPTY. The token file has nothing in it, so the MCP server refuses "
        "every request.", "red"),
}


def _parse_token_response(raw: str, ctx: click.Context) -> dict:
    """`_parse_response` for a reply that can hold a secret.

    `_parse_response` prints the raw reply when it cannot parse it. That is
    right for every other verb and wrong here: the reply to `enable` and
    `rotate` carries the token, so one stray line around the JSON would put
    the token on the terminal inside an error message. This never prints what
    the box sent.
    """
    raw = (raw or "").strip()
    if not raw:
        click.secho("No response from box. Check connectivity with 'lager hello'.", fg="red", err=True)
        ctx.exit(1)
    for candidate in [raw] + [line.strip() for line in reversed(raw.splitlines())]:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    click.secho(
        "The box sent a reply that is not valid JSON. It is not shown here, "
        "because it can contain the token.", fg="red", err=True)
    click.secho(
        "Run `lager box-config mcp-token status` to see the state the box is in.",
        fg="red", err=True)
    ctx.exit(1)


def _mcp_token_unsupported(payload: dict) -> bool:
    """True when the box predates the mcp-token verbs. See _network_mode_unsupported."""
    err = " ".join(
        str(e) for e in (payload.get("errors") or []) + [payload.get("error") or ""]
    )
    return "unknown command" in err and "mcp-token" in err


def _mcp_token_call(ctx: click.Context, resolved: str, verb: str, doing: str) -> dict:
    payload = _parse_token_response(
        _run_box_config_py(ctx, resolved, verb, allow_ssh_fallback=True), ctx)
    if payload.get("ok"):
        return payload
    if _mcp_token_unsupported(payload):
        click.secho(
            f"{resolved} runs a lager that predates the MCP token. "
            "Run `lager update` on it first.", fg="red", err=True)
        ctx.exit(1)
    click.secho(f"Failed to {doing}:", fg="red", err=True)
    _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
    ctx.exit(1)


def _echo_new_mcp_token(resolved: str, token: str) -> None:
    client_entry = {
        "mcpServers": {
            "lager": {
                "url": f"http://{resolved}:{_MCP_PORT}/mcp",
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }
    click.echo("")
    click.echo(f"  {token}")
    click.echo("")
    click.secho(
        "This is the only time the token is shown. Lager keeps no copy that it "
        "can show again.", fg="yellow")
    click.echo("If you lose it, run `lager box-config mcp-token rotate` and update every client.")
    click.echo("")
    click.echo("MCP client configuration:")
    click.echo(json.dumps(client_entry, indent=2))
    click.echo("")
    click.echo(
        f"The token is in effect now. Port {_MCP_PORT} is plain HTTP, so the token "
        "crosses the network unencrypted.")


@box_config.group(
    "mcp-token",
    help="Manage the optional bearer token on the box MCP server (port 8100).",
)
def mcp_token_group() -> None:
    pass


@mcp_token_group.command(
    "status",
    help="Show whether the box MCP server asks for a token. Never shows the token.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def mcp_token_status_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    resolved = _resolve_box(ctx, box)
    payload = _mcp_token_call(ctx, resolved, verbs.MCP_TOKEN_STATUS, "read the MCP token state")
    state = str(payload.get("state") or "unknown")
    if as_json:
        click.echo(json.dumps({"box": resolved, "state": state}, indent=2))
        return
    text, color = _MCP_TOKEN_STATES.get(state, (state, "yellow"))
    click.secho(f"{resolved}: MCP token {text}", fg=color)
    if state in ("unreadable", "empty"):
        click.echo(
            "Run `lager box-config mcp-token rotate` to replace the file, or "
            "`disable` to remove it.")


@mcp_token_group.command(
    "enable",
    help="Create the token and show it once. MCP clients must send it from then on.",
)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def mcp_token_enable_cmd(ctx: click.Context, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    payload = _mcp_token_call(ctx, resolved, verbs.MCP_TOKEN_ENABLE, "enable the MCP token")
    click.secho(f"MCP token enabled on {resolved}.", fg="green")
    _echo_new_mcp_token(resolved, str(payload.get("token") or ""))


@mcp_token_group.command(
    "rotate",
    help="Replace the token and show the new one once. The old token stops working at once.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation")
@click.pass_context
def mcp_token_rotate_cmd(ctx: click.Context, box: Optional[str], yes: bool) -> None:
    resolved = _resolve_box(ctx, box)
    if not yes:
        click.confirm(
            f"Every MCP client of {resolved} stops working until it has the new token. Rotate?",
            abort=True)
    payload = _mcp_token_call(ctx, resolved, verbs.MCP_TOKEN_ROTATE, "rotate the MCP token")
    click.secho(f"MCP token rotated on {resolved}.", fg="green")
    _echo_new_mcp_token(resolved, str(payload.get("token") or ""))


@mcp_token_group.command(
    "disable",
    help="Remove the token. The box MCP server then asks for no credential.",
)
@click.option("--box", help="Lager Box name or IP")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation")
@click.pass_context
def mcp_token_disable_cmd(ctx: click.Context, box: Optional[str], yes: bool) -> None:
    resolved = _resolve_box(ctx, box)
    if not yes:
        click.confirm(
            f"Anything that can reach port {_MCP_PORT} on {resolved} will be able to "
            "use its MCP server. Disable the token?", abort=True)
    payload = _mcp_token_call(ctx, resolved, verbs.MCP_TOKEN_DISABLE, "disable the MCP token")
    if payload.get("previous") == "disabled":
        click.secho(f"No MCP token was set on {resolved}.", fg="yellow")
        return
    click.secho(f"MCP token removed from {resolved}.", fg="green")
    click.echo("The MCP server asks for no credential now.")


# ---------------------------------------------------------------------------
# cargo_packages: in-container Rust crates installed during container start
# ---------------------------------------------------------------------------

@box_config.group("cargo", help="Manage in-container cargo crates.")
def cargo_group() -> None:
    pass


@cargo_group.command("list", help="List configured cargo crates.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def cargo_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="cargo_packages", empty_msg="No cargo crates configured.",
        formatter=str, as_json=as_json,
    )


@cargo_group.command("add", help="Add one or more cargo crates to the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def cargo_add_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    payload_json = json.dumps({"packages": list(packages)})
    raw = _run_box_config_py(ctx, resolved, verbs.CARGO_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add cargo crates:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    added = payload.get("added") or list(packages)
    click.secho(f"Added {len(added)} cargo crate(s) on {resolved}: " + ", ".join(added), fg="green")
    click.echo("Run `lager box-config apply` to install them in the container.")


@cargo_group.command("remove", help="Remove one or more cargo crates from the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def cargo_remove_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.CARGO_REMOVE, *packages)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to remove cargo crates:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} cargo crate(s): " + ", ".join(removed), fg="green")
        click.echo(
            "Run `lager box-config apply` to record the change. Note: existing "
            "installs in the container are not auto-uninstalled."
        )
    else:
        click.secho("No matching cargo crates were configured.", fg="yellow")


# ---------------------------------------------------------------------------
# npm_packages: in-container Node.js packages installed during container start
# ---------------------------------------------------------------------------

@box_config.group("npm", help="Manage in-container npm packages.")
def npm_group() -> None:
    pass


@npm_group.command("list", help="List configured npm packages.")
@click.option("--box", help="Lager Box name or IP")
@click.option("--json", "as_json", is_flag=True, default=json_flag_default, help="Output raw JSON")
@click.pass_context
def npm_list_cmd(ctx: click.Context, box: Optional[str], as_json: bool) -> None:
    _list_field(
        ctx, box, key="npm_packages", empty_msg="No npm packages configured.",
        formatter=str, as_json=as_json,
    )


@npm_group.command("add", help="Add one or more npm packages to the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def npm_add_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    payload_json = json.dumps({"packages": list(packages)})
    raw = _run_box_config_py(ctx, resolved, verbs.NPM_ADD, payload_json)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to add npm packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    added = payload.get("added") or list(packages)
    click.secho(f"Added {len(added)} npm package(s) on {resolved}: " + ", ".join(added), fg="green")
    click.echo("Run `lager box-config apply` to install them in the container.")


@npm_group.command("remove", help="Remove one or more npm packages from the box config.")
@click.argument("packages", nargs=-1, required=True)
@click.option("--box", help="Lager Box name or IP")
@click.pass_context
def npm_remove_cmd(ctx: click.Context, packages: tuple, box: Optional[str]) -> None:
    resolved = _resolve_box(ctx, box)
    raw = _run_box_config_py(ctx, resolved, verbs.NPM_REMOVE, *packages)
    payload = _parse_response(raw, ctx)
    if not payload.get("ok"):
        click.secho("Failed to remove npm packages:", fg="red", err=True)
        _print_errors(payload.get("errors") or [payload.get("error", "unknown error")])
        ctx.exit(1)
    removed = payload.get("removed") or []
    if removed:
        click.secho(f"Removed {len(removed)} npm package(s): " + ", ".join(removed), fg="green")
        click.echo(
            "Run `lager box-config apply` to record the change. Note: existing "
            "installs in the container are not auto-uninstalled."
        )
    else:
        click.secho("No matching npm packages were configured.", fg="yellow")
