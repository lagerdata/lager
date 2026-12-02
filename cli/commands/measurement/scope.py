# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    Scope commands (analog nets using local nets)
"""
from __future__ import annotations

import json

import click
from ...output import json_flag_default
from ...context import get_impl_path, get_default_net
from ..development.python import run_python_internal
from ..utility.webcam import (
    _display_url, _gated_link_note, _gated_token, _open_in_browser,
    _token_withheld, _viewer_url,
)
from ...core.net_group import NetGroup
from ...core.param_types import HexParamType
from ...core.utils import StreamDatatypes, normalize_exit_code
from ...core.net_helpers import (
    require_netname,
    resolve_box,
    resolve_box_locked,
    run_net_py,
    validate_net,
    validate_net_exists,
    display_nets,
    run_backend,
    post_net_command,
)

SCOPE_ROLE = "scope"
# The scope itself and one of its channels. `lager scope` addresses both:
# the timebase and the trigger belong to the instrument, coupling and
# volts/div to a channel, and the box decides which a given action needs.
SCOPE_CHANNEL_ROLE = "scope-channel"
SCOPE_ROLES = (SCOPE_ROLE, SCOPE_CHANNEL_ROLE)

# Validation constants for oscilloscope settings
# These are typical ranges for bench oscilloscopes (Rigol MSO5000, PicoScope, etc.)
MIN_VOLTS_PER_DIV = 0.001   # 1mV/div minimum
MAX_VOLTS_PER_DIV = 100.0   # 100V/div maximum
MIN_TIME_PER_DIV = 1e-9     # 1ns/div minimum
MAX_TIME_PER_DIV = 50.0     # 50s/div maximum
MIN_CAPTURE_DURATION = 0.001  # 1ms minimum capture
MAX_CAPTURE_DURATION = 3600.0  # 1 hour maximum capture
MIN_SAMPLES = 1
MAX_SAMPLES = 100_000_000   # 100M samples max


def _validate_scale(ctx, volts_per_div: float) -> None:
    """Validate volts per division is within acceptable range."""
    if volts_per_div < MIN_VOLTS_PER_DIV or volts_per_div > MAX_VOLTS_PER_DIV:
        click.secho(
            f"Error: Volts/div must be between {MIN_VOLTS_PER_DIV} and {MAX_VOLTS_PER_DIV}, got {volts_per_div}",
            fg='red', err=True
        )
        click.secho(f"  Typical values: 0.001 (1mV), 0.1 (100mV), 1.0 (1V), 10.0 (10V)", err=True)
        ctx.exit(1)


def _validate_timebase(ctx, seconds_per_div: float) -> None:
    """Validate timebase is within acceptable range."""
    if seconds_per_div < MIN_TIME_PER_DIV or seconds_per_div > MAX_TIME_PER_DIV:
        click.secho(
            f"Error: Timebase must be between {MIN_TIME_PER_DIV} and {MAX_TIME_PER_DIV} seconds/div, got {seconds_per_div}",
            fg='red', err=True
        )
        click.secho(f"  Typical values: 0.000001 (1us), 0.001 (1ms), 0.1 (100ms), 1.0 (1s)", err=True)
        ctx.exit(1)


def _validate_duration(ctx, duration: float) -> None:
    """Validate capture duration is within acceptable range."""
    if duration < MIN_CAPTURE_DURATION or duration > MAX_CAPTURE_DURATION:
        click.secho(
            f"Error: Duration must be between {MIN_CAPTURE_DURATION} and {MAX_CAPTURE_DURATION} seconds, got {duration}",
            fg='red', err=True
        )
        ctx.exit(1)


def _validate_samples(ctx, samples: int) -> None:
    """Validate sample count is within acceptable range."""
    if samples < MIN_SAMPLES or samples > MAX_SAMPLES:
        click.secho(
            f"Error: Sample count must be between {MIN_SAMPLES} and {MAX_SAMPLES:,}, got {samples:,}",
            fg='red', err=True
        )
        ctx.exit(1)


def _is_daemon_scope(instrument: str) -> bool:
    """Whether the box drives this scope through an oscilloscope daemon: a
    PicoScope, or a Rigol MSO5000."""
    lowered = (instrument or "").lower()
    return any(make in lowered for make in ("pico", "rigol", "mso5"))


# ---------- helpers ----------

def _require_netname(ctx) -> str:
    return require_netname(ctx, "scope")


def _resolve_box(ctx, box):
    return resolve_box_locked(ctx, box, 'scope')


def _validate_scope_net(ctx, box_ip: str, netname: str) -> dict | None:
    """
    Validate that a net exists and is a scope net.

    Returns the net dict if valid, None otherwise.
    Error message with available nets is displayed if validation fails.
    """
    return validate_net_exists(ctx, box_ip, netname, SCOPE_ROLES)


def _channel_letter(value) -> str | None:
    """The letter of a channel given as B, b, 2, CH2 and the like, else None."""
    text = str(value).strip().upper()
    for prefix in ("CHANNEL", "CHAN", "CH"):
        if text.startswith(prefix) and text[len(prefix):].isdigit():
            text = text[len(prefix):]
            break
    if text.isdigit() and 1 <= int(text) <= 26:
        return chr(ord("A") + int(text) - 1)
    if len(text) == 1 and "A" <= text <= "Z":
        return text
    return None


def _net_channel(net: dict) -> str | None:
    """The channel letter a scope-channel net is wired to, else None.

    Must agree with lager.nets.scope_migration.pin_of, which decides the
    channel on the box: the record's pin, else the first mapping that names
    one, with zero standing for none.
    """
    if net.get("role") != SCOPE_CHANNEL_ROLE:
        return None
    candidates = [net.get("pin")]
    for mapping in net.get("mappings") or []:
        candidates += [mapping.get("pin"), mapping.get("channel")]
    for value in candidates:
        if value is None or str(value).strip() in ("", "0"):
            continue
        return _channel_letter(value)
    return None


def _unit(net: dict) -> tuple[str, str]:
    """Which physical scope a net belongs to, as the box tells them apart."""
    return ((net.get("instrument") or "").lower(), (net.get("address") or "").lower())


def _trigger_source(ctx, box_ip: str, net: dict, source: str) -> str:
    """The channel letter a PicoScope trigger's --source names.

    A channel letter or number names it directly. Anything else has to be a
    channel net on the same scope, the form the Rigol triggers take.
    """
    letter = _channel_letter(source)
    if letter is not None:
        return letter
    record = next((n for n in run_net_py(ctx, box_ip, "list")
                   if n.get("name") == source and n.get("role") in SCOPE_ROLES), None)
    if record is None:
        click.secho(f"Error: --source takes a channel (A to D, or 1 to 4) or a scope "
                    f"channel net, not '{source}'", fg="red", err=True)
        ctx.exit(1)
    if _unit(record) != _unit(net):
        click.secho(f"Error: '{source}' is a channel of a different scope", fg="red", err=True)
        ctx.exit(1)
    letter = _net_channel(record)
    if letter is None:
        click.secho(f"Error: '{source}' is not one of the scope's channels", fg="red", err=True)
        ctx.exit(1)
    return letter


# Actions the box implements in-process (net_command.ROLE_ACTIONS["scope"]),
# for both PicoScope and Rigol. These go over POST :9000/net/command -- the
# same endpoint and the same handler the web UI's CLI uses -- rather than
# uploading and exec'ing cli/impl/measurement/scope.py per call.
#
# Everything not listed stays on the exec path: the UART/I2C/SPI/pulse bus
# triggers are Rigol-only SCPI sequences that the in-process handler does not
# implement, and silently routing them here would turn a working Rigol
# command into an "unknown action" error.
#
# `lager scope ... cursor` is the exception that is not Rigol's: a Rigol's
# cursors are markers on the instrument's own screen, driven by SCPI, and
# `net.cursor.*` still raises for a PicoScope because it has no screen to put
# them on. These place markers over the captured samples instead, which the
# box computes and the web UI draws, so they are warm actions.
_WARM_ACTIONS = frozenset({
    "enable_net", "disable_net",
    "start_capture", "start_single", "stop_capture", "force_trigger",
    "autoscale",
    "set_scale", "get_scale",
    "set_timebase", "get_timebase",
    "set_coupling", "get_coupling",
    "set_probe", "get_probe",
    "set_offset", "get_offset",
    "set_time_offset", "get_time_offset",
    "set_cursor", "get_cursor", "clear_cursor", "measure_cursor",
    "trigger_edge",
    "capabilities",
    "measure_vpp", "measure_vmax", "measure_vmin", "measure_vrms",
    "measure_vavg", "measure_period", "measure_freq",
    "measure_dc_pos", "measure_dc_neg",
    "measure_pulse_width_pos", "measure_pulse_width_neg",
    "measure_rise_time", "measure_fall_time",
    "get_state", "get_trigger", "get_trigger_holdoff", "set_trigger_holdoff",
    "set_acquire", "get_acquire", "set_roll", "get_roll",
    "set_display", "get_display", "fft",
})


def _run_measurement(ctx, box, action: str, mcu, display: bool, cursor: bool):
    """Take one measurement, on either a PicoScope or a Rigol.

    Measurements used to be a Rigol-only path: for a PicoScope the box printed
    "Measurements are not supported for PicoScope devices" and exited 0. The
    daemon now computes them from the captured block, so the warm endpoint
    answers for both instruments.

    ``--display`` and ``--cursor`` put the reading on the instrument's own
    screen, which only a Rigol has, so those keep the exec path rather than
    being quietly dropped.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    if not display and not cursor:
        post_net_command(ctx, box_ip, netname, action, role=SCOPE_ROLE)
        return

    data = {
        "action": action,
        "mcu": mcu,
        "params": {
            "netname": netname,
            "display": display,
            "cursor": cursor,
        },
    }
    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


def _run_backend(ctx, dut, action: str, **params):
    """Run a scope action, preferring the box's warm in-process handler."""
    if action in _WARM_ACTIONS:
        netname = params.pop("netname", None) or _require_netname(ctx)
        # The exec path took these; the warm endpoint resolves the role and
        # net itself, so drop them rather than sending unknown parameters.
        params.pop("mcu", None)
        params.pop("role", None)
        return post_net_command(
            ctx, dut, netname, action, role=SCOPE_ROLE, **params)

    return run_backend(ctx, dut, "scope.py", action, role=SCOPE_ROLE, **params)


# ---------- CLI ----------

@click.group(cls=NetGroup, invoke_without_command=True)
@click.argument("NETNAME", required=False, metavar="[NET_NAME]")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def scope(ctx, box, netname):
    """Control oscilloscope settings"""
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'scope')

    if netname is not None:
        ctx.obj.netname = netname

    if ctx.invoked_subcommand is None:
        # Listing only reads saved nets: no auto-lock, and it proceeds under
        # another holder's lock.
        box_ip = resolve_box(ctx, box, read_only=True)
        display_nets(ctx, box_ip, None, SCOPE_ROLES, "scope")


scope.net_examples = [
    "lager scope scope1 enable --box <BOX>",
    "lager scope scope1 scale 0.5 --box <BOX>",
    "lager scope scope1 timebase 1e-3 --box <BOX>",
    "lager scope scope1 start --box <BOX>",
    "lager scope --box <BOX>                (list scope nets)",
]


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def disable(ctx, box, mcu):
    """Disable scope channel"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "disable_net", netname=netname, mcu=mcu)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def enable(ctx, box, mcu):
    """Enable scope channel"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "enable_net", netname=netname, mcu=mcu)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
@click.option("--single", is_flag=True, help="Capture single waveform then stop")
def start(ctx, box, mcu, single):
    """Start waveform capture (continuous or single)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    action = "start_single" if single else "start_capture"
    _run_backend(ctx, box_ip, action, netname=netname, mcu=mcu)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def stop(ctx, box, mcu):
    """Stop waveform capture"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "stop_capture", netname=netname, mcu=mcu)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def force(ctx, box, mcu):
    """Force trigger manually (bypass trigger condition)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "force_trigger", netname=netname, mcu=mcu)


@scope.command()
@click.argument("volts_per_div", type=float)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def scale(ctx, volts_per_div, box, mcu):
    """
    Set vertical scale (volts per division)
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    # Validate scale range
    _validate_scale(ctx, volts_per_div)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "set_scale", netname=netname, mcu=mcu,
                 volts_per_div=volts_per_div)


CHANNEL_COUPLING_CHOICES = click.Choice(("dc", "ac", "gnd"))


@scope.command()
@click.argument("mode", type=CHANNEL_COUPLING_CHOICES)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def coupling(ctx, mode, box, mcu):
    """
    Set channel coupling mode (dc, ac, or gnd)
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "set_coupling", netname=netname, mcu=mcu, mode=mode)


PROBE_CHOICES = click.Choice(("1", "10", "100", "1000"))


@scope.command()
@click.argument("ratio", type=PROBE_CHOICES)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def probe(ctx, ratio, box, mcu):
    """
    Set probe attenuation ratio (1x, 10x, 100x, 1000x)
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "set_probe", netname=netname, mcu=mcu, ratio=int(ratio))


@scope.command()
@click.argument("seconds_per_div", type=float)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def timebase(ctx, seconds_per_div, box, mcu):
    """
    Set horizontal timebase (seconds per division)
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    # Validate timebase range
    _validate_timebase(ctx, seconds_per_div)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "set_timebase", netname=netname, mcu=mcu,
                 seconds_per_div=seconds_per_div)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def autoscale(ctx, box, mcu):
    """
    Automatically adjust vertical scale and timebase (Rigol only)
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    click.echo("Running autoscale (this can take 10-15 seconds)...")
    _run_backend(ctx, box_ip, "autoscale", netname=netname, mcu=mcu)


@scope.group()
def measure():
    """Measure waveform characteristics

    Works on both a Rigol and a PicoScope. Only --display and --cursor are
    Rigol-only: they put the reading on the instrument's own screen, which a
    PicoScope does not have.
    """
    pass


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def period(ctx, mcu, box, display, cursor):
    """Measure waveform period"""
    _run_measurement(ctx, box, "measure_period", mcu, display, cursor)


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def freq(ctx, mcu, box, display, cursor):
    """Measure waveform frequency"""
    _run_measurement(ctx, box, "measure_freq", mcu, display, cursor)


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def vpp(ctx, mcu, box, display, cursor):
    """Measure peak-to-peak voltage"""
    _run_measurement(ctx, box, "measure_vpp", mcu, display, cursor)


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def vmax(ctx, mcu, box, display, cursor):
    """Measure maximum voltage"""
    _run_measurement(ctx, box, "measure_vmax", mcu, display, cursor)


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def vmin(ctx, mcu, box, display, cursor):
    """Measure minimum voltage"""
    _run_measurement(ctx, box, "measure_vmin", mcu, display, cursor)


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def vrms(ctx, mcu, box, display, cursor):
    """Measure RMS voltage"""
    _run_measurement(ctx, box, "measure_vrms", mcu, display, cursor)


@measure.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def vavg(ctx, mcu, box, display, cursor):
    """Measure average voltage"""
    _run_measurement(ctx, box, "measure_vavg", mcu, display, cursor)


@measure.command("pulse-width-pos")
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def pulse_width_pos(ctx, mcu, box, display, cursor):
    """Measure positive pulse width"""
    _run_measurement(ctx, box, "measure_pulse_width_pos", mcu, display, cursor)


@measure.command("pulse-width-neg")
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def pulse_width_neg(ctx, mcu, box, display, cursor):
    """Measure negative pulse width"""
    _run_measurement(ctx, box, "measure_pulse_width_neg", mcu, display, cursor)


@measure.command("duty-cycle-pos")
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def duty_cycle_pos(ctx, mcu, box, display, cursor):
    """Measure positive duty cycle"""
    _run_measurement(ctx, box, "measure_dc_pos", mcu, display, cursor)


@measure.command("duty-cycle-neg")
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--display", is_flag=True, help="Display measurement on screen")
@click.option("--cursor", is_flag=True, help="Enable measurement cursor")
def duty_cycle_neg(ctx, mcu, box, display, cursor):
    """Measure negative duty cycle"""
    _run_measurement(ctx, box, "measure_dc_neg", mcu, display, cursor)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def status(ctx, box):
    """Show every scope setting: channels, timebase, trigger, acquisition

    One request, answered from what the box last applied -- the same state
    the web UI draws its controls from.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "get_state", netname=netname)


@scope.group(invoke_without_command=True)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def trigger(ctx, box):
    """Configure trigger settings, or show them with no subcommand"""
    if ctx.invoked_subcommand is not None:
        return
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "get_trigger", netname=netname)


MODE_CHOICES = click.Choice(("normal", "auto", "single"))
COUPLING_CHOICES = click.Choice(("dc", "ac", "low_freq_rej", "high_freq_rej"))


@trigger.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mode", type=MODE_CHOICES, help="Trigger mode")
@click.option("--coupling", type=COUPLING_CHOICES,
              help="Trigger-path coupling filter (Rigol only; not the "
                   "channel's input coupling, which is `scope coupling`)")
@click.option("--source", required=False, metavar="NET",
              help="Trigger source: a channel net, or on a PicoScope also A to D or 1 to 4")
@click.option("--slope", type=click.Choice(("rising", "falling", "both")), help="Trigger slope")
@click.option("--level", type=click.FLOAT, help="Trigger level")
def edge(ctx, mcu, box, mode, coupling, source, slope, level):
    """Set edge trigger (works with both PicoScope and Rigol)

    Only the settings named are changed. --mode and --coupling used to
    default to normal and dc, so adjusting a level re-applied both: a trigger
    armed for single went back to normal, and an AC-coupled trigger to DC,
    without either being asked for.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    net = _validate_scope_net(ctx, box_ip, netname)
    if net is None:
        return  # Error already displayed with available nets

    # A daemon-driven scope's edge trigger is the box's in-process handler,
    # which reports a refused setting as the failure it is. The script this
    # used to run read every refusal as success -- a level beyond the range
    # printed "Trigger configured successfully" -- and ignored --source.
    if _is_daemon_scope(str(net.get("instrument") or "")):
        params = {key: value for key, value in (
            ("mode", mode), ("coupling", coupling), ("source", source),
            ("slope", slope), ("level", level)) if value is not None}
        if not params:
            click.secho("Error: give at least one of --mode, --source, --slope, --level",
                        fg="red", err=True)
            ctx.exit(1)
        if "source" in params:
            params["source"] = _trigger_source(ctx, box_ip, net, source)
        post_net_command(ctx, box_ip, netname, "trigger_edge", role=SCOPE_ROLE, **params)
        return

    data = {
        "action": "trigger_edge",
        "mcu": mcu,
        "params": {
            "netname": netname,
            "mode": mode,
            "coupling": coupling,
            "source": source,
            "slope": slope,
            "level": level,
        }
    }

    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


@trigger.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mode", default="normal", type=MODE_CHOICES, help="Trigger mode", show_default=True)
@click.option("--coupling", default="dc", type=COUPLING_CHOICES, help="Coupling mode", show_default=True)
@click.option("--source", required=False, help="Trigger source", metavar="NET")
@click.option("--level", type=click.FLOAT, help="Trigger level")
@click.option("--baud", type=click.INT, default=9600, help="Baud rate", show_default=True)
@click.option("--parity", type=click.Choice(("none", "even", "odd")), default="none", help="Parity", show_default=True)
@click.option("--stop-bits", type=click.Choice(("1", "1.5", "2")), default="1", help="Stop bits", show_default=True)
@click.option("--data-width", type=click.IntRange(5, 8), default=8, help="Data width (bits)", show_default=True)
@click.option("--trigger-on", type=click.Choice(("start", "data", "error", "cerror")), default="start", help="Trigger condition: error is a framing error, cerror a parity error", show_default=True)
@click.option("--data", type=HexParamType(), required=False, help="Data value to match (hex)")
def uart(ctx, mcu, box, mode, coupling, source, level, baud, parity, stop_bits, data_width, trigger_on, data):
    """Set UART trigger (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "trigger_uart", netname=netname, mcu=mcu, mode=mode,
                 coupling=coupling, source=source, level=level, trigger_on=trigger_on,
                 parity=parity, stop_bits=stop_bits, baud=baud, data_width=data_width, data=data)


@trigger.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mode", default="normal", type=MODE_CHOICES, help="Trigger mode", show_default=True)
@click.option("--coupling", default="dc", type=COUPLING_CHOICES, help="Coupling mode", show_default=True)
@click.option("--source-scl", required=False, help="SCL source net", metavar="NET")
@click.option("--source-sda", required=False, help="SDA source net", metavar="NET")
@click.option("--level-scl", type=click.FLOAT, help="SCL trigger level")
@click.option("--level-sda", type=click.FLOAT, help="SDA trigger level")
@click.option("--trigger-on", type=click.Choice(("start", "restart", "stop", "ack_miss", "address", "data", "addr_data")), default="start", help="Trigger condition", show_default=True)
@click.option("--address", type=HexParamType(), required=False, help="I2C address (hex)")
@click.option("--addr-width", type=click.Choice(("7", "8", "10")), default="7", help="Address width (bits)", show_default=True)
@click.option("--data", type=HexParamType(), required=False, help="Data value to match (hex)")
@click.option("--data-width", type=click.IntRange(1, 5), default=1, help="Data width (bytes)", show_default=True)
@click.option("--direction", type=click.Choice(("read", "write", "read_write")), default="read_write", help="Transfer direction", show_default=True)
def i2c(ctx, mcu, box, mode, coupling, source_scl, source_sda, level_scl, level_sda,
        trigger_on, address, addr_width, data, data_width, direction):
    """Set I2C trigger (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "trigger_i2c", netname=netname, mcu=mcu, mode=mode,
                 coupling=coupling, source_scl=source_scl, level_scl=level_scl,
                 source_sda=source_sda, level_sda=level_sda, trigger_on=trigger_on,
                 address=address, addr_width=addr_width, data=data, data_width=data_width,
                 direction=direction)


@trigger.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mode", default="normal", type=MODE_CHOICES, help="Trigger mode", show_default=True)
@click.option("--coupling", default="dc", type=COUPLING_CHOICES, help="Coupling mode", show_default=True)
@click.option("--source-mosi-miso", required=False, help="MOSI/MISO source net", metavar="NET")
@click.option("--source-sck", required=False, help="SCK source net", metavar="NET")
@click.option("--source-cs", required=False, help="CS source net", metavar="NET")
@click.option("--level-mosi-miso", type=click.FLOAT, help="MOSI/MISO trigger level")
@click.option("--level-sck", type=click.FLOAT, help="SCK trigger level")
@click.option("--level-cs", type=click.FLOAT, help="CS trigger level")
@click.option("--trigger-on", type=click.Choice(("timeout", "cs")), default="cs", help="Trigger condition", show_default=True)
@click.option("--data", type=HexParamType(), required=False, help="Data value to match (hex)")
@click.option("--data-width", type=click.IntRange(4, 32), default=8, help="Data width (bits)", show_default=True)
@click.option("--clk-slope", type=click.Choice(("rising", "falling")), default="rising", help="Clock edge", show_default=True)
@click.option("--cs-idle", type=click.Choice(("high", "low")), default="high", help="CS idle state", show_default=True)
@click.option("--timeout", type=click.FLOAT, required=False, help="Timeout value (seconds)")
def spi(ctx, mcu, box, mode, coupling, source_mosi_miso, source_sck, source_cs,
        level_mosi_miso, level_sck, level_cs, trigger_on, data, data_width, clk_slope, cs_idle, timeout):
    """Set SPI trigger (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "trigger_spi", netname=netname, mcu=mcu, mode=mode,
                 coupling=coupling, source_mosi_miso=source_mosi_miso, source_sck=source_sck,
                 source_cs=source_cs, level_mosi_miso=level_mosi_miso, level_sck=level_sck,
                 level_cs=level_cs, data=data, data_width=data_width, clk_slope=clk_slope,
                 trigger_on=trigger_on, cs_idle=cs_idle, timeout=timeout)


@trigger.command()
@click.pass_context
@click.option("--mcu", required=False)
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mode", default="normal", type=MODE_CHOICES, help="Trigger mode", show_default=True)
@click.option("--coupling", default="dc", type=COUPLING_CHOICES, help="Coupling mode", show_default=True)
@click.option("--source", required=False, help="Trigger source", metavar="NET")
@click.option("--level", type=click.FLOAT, help="Trigger level")
@click.option("--trigger-on", type=click.Choice(("positive", "negative", "positive_greater", "negative_greater", "positive_less", "negative_less")), default="positive", help="Trigger condition", show_default=True)
@click.option("--upper", type=click.FLOAT, required=False, help="Upper pulse width limit (seconds)")
@click.option("--lower", type=click.FLOAT, required=False, help="Lower pulse width limit (seconds)")
def pulse(ctx, mcu, box, mode, coupling, source, level, trigger_on, upper, lower):
    """Set pulse width trigger (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    _run_backend(ctx, box_ip, "trigger_pulse", netname=netname, mcu=mcu, mode=mode,
                 coupling=coupling, source=source, level=level, trigger_on=trigger_on,
                 upper=upper, lower=lower)


@trigger.command()
@click.argument("seconds", type=click.FloatRange(0.0, 10.0), required=False)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def holdoff(ctx, seconds, box):
    """Ignore triggers for SECONDS after each one (0 to 10); show it with none

    Steadies the trace on a signal with several edges that cross the level,
    such as a burst or a serial byte, by waiting out the rest of one before
    triggering on the next.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    if seconds is None:
        _run_backend(ctx, box_ip, "get_trigger_holdoff", netname=netname)
    else:
        _run_backend(ctx, box_ip, "set_trigger_holdoff", netname=netname, seconds=seconds)


ACQUIRE_CHOICES = click.Choice(("normal", "average", "peak"))


@scope.command()
@click.argument("mode", type=ACQUIRE_CHOICES, required=False)
@click.option("--count", type=click.IntRange(1, 1024),
              help="Captures to average, for average mode (default 16)")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def acquire(ctx, mode, count, box):
    """Set how captures combine (normal, average, peak); show it with none

    average is a running mean of the last --count captures, which takes
    random noise down by the square root of the count. peak keeps the
    minimum and maximum of every sample interval, where the unit can.
    A Rigol averages a power of two from 2 to 1024 captures.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    if mode is None:
        if count is not None:
            click.secho("Error: --count needs a mode, e.g. `acquire average --count 64`",
                        fg="red", err=True)
            ctx.exit(1)
        _run_backend(ctx, box_ip, "get_acquire", netname=netname)
        return
    params = {"mode": mode}
    if count is not None:
        params["count"] = count
    _run_backend(ctx, box_ip, "set_acquire", netname=netname, **params)


@scope.command()
@click.argument("mode", type=click.Choice(("auto", "on", "off")), required=False)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def roll(ctx, mode, box):
    """Stream slow timebases continuously (auto, on, off); show it with none

    auto rolls at 50 ms/div and slower while the trigger is in auto, as a
    bench scope does. on rolls at any timebase and ignores the trigger.
    A scope with no roll mode, such as a Rigol, refuses on.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    if mode is None:
        _run_backend(ctx, box_ip, "get_roll", netname=netname)
    else:
        _run_backend(ctx, box_ip, "set_roll", netname=netname, mode=mode)


@scope.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--channel", required=False, help="Channel to analyze (default: the net's own)")
@click.option("--window", type=click.Choice(("hann", "hamming", "blackman", "flattop", "rectangular")),
              default="hann", show_default=True, help="FFT window")
@click.option("--peaks", type=click.IntRange(1, 50), default=5, show_default=True,
              help="How many of the strongest components to report")
def fft(ctx, box, channel, window, peaks):
    """Report the strongest frequency components of a channel

    Computed on the box from the capture on screen. Amplitudes are RMS volts
    at the probe tip, in dBV.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    params = {"window": window, "peaks": peaks}
    if channel:
        params["channel"] = channel
    _run_backend(ctx, box_ip, "fft", netname=netname, **params)


@scope.group("display", invoke_without_command=True)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def display_group(ctx, box):
    """Set how the web UI draws the trace, or show it with no subcommand

    Held on the box, so a page that is already open follows a change made
    here.

    \b
    lager scope picoscope1 display persistence 2     # traces fade over 2 s
    lager scope picoscope1 display xy on             # B against A
    lager scope picoscope1 display zoom 8 --center 0.001
    lager scope picoscope1 display math a-b
    lager scope picoscope1 display fft a
    """
    if ctx.invoked_subcommand is not None:
        return
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "get_display", netname=netname)


def _set_display(ctx, box, **settings):
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "set_display", netname=netname, **settings)


@display_group.command("persistence")
@click.argument("value")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def display_persistence(ctx, value, box):
    """Let traces linger: seconds (up to 60), infinite, or off"""
    _set_display(ctx, box, persistence=value)


@display_group.command("xy")
@click.argument("state", type=click.Choice(("on", "off")))
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def display_xy(ctx, state, box):
    """Plot channel B against channel A instead of against time"""
    _set_display(ctx, box, xy=state)


@display_group.command("zoom")
@click.argument("factor")
@click.option("--center", type=float, default=0.0, show_default=True,
              help="Time to zoom around, in seconds from the trigger")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def display_zoom(ctx, factor, center, box):
    """Magnify the capture by FACTOR (1 to 1000), or off"""
    if factor.lower() == "off":
        zoom = "off"
    else:
        try:
            zoom = {"factor": float(factor), "center": center}
        except ValueError:
            click.secho("Error: zoom is a factor from 1 to 1000, or off; got %r" % factor,
                        fg="red", err=True)
            ctx.exit(1)
    _set_display(ctx, box, zoom=zoom)


@display_group.command("math")
@click.argument("expr")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def display_math(ctx, expr, box):
    """Draw a trace computed from two channels: a+b, a-b, a*b, or off"""
    _set_display(ctx, box, math=expr)


@display_group.command("fft")
@click.argument("channel")
@click.option("--window", type=click.Choice(("hann", "hamming", "blackman", "flattop", "rectangular")),
              default="hann", show_default=True, help="FFT window")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def display_fft(ctx, channel, window, box):
    """Show a spectrum pane for CHANNEL, or off"""
    value = "off" if channel.lower() == "off" else {"channel": channel, "window": window}
    _set_display(ctx, box, fft=value)


@scope.group(invoke_without_command=True)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def cursor(ctx, box, mcu):
    """Place cursors over the capture and read the deltas

    Typed, not dragged: there is no knob for these and no handle on the plot
    to grab. With no subcommand, reads whatever cursors are set.

    ``time``, ``volts`` and ``off`` mark up the captured samples of a
    PicoScope. The box holds the pair, so one placed here is the pair the web
    UI draws. Times are seconds relative to the trigger -- negative is before
    it -- and volts are at the probe tip.

    ``set-a``, ``set-b``, ``move-a``, ``move-b`` and ``hide`` are a different
    thing that shares the name: markers on a Rigol's own front display,
    driven over SCPI. A PicoScope has no display to put them on.

    \b
    lager scope scope1 cursor time 0.001 0.002   # a pair 1 ms apart
    lager scope scope1 cursor                    # read them
    lager scope scope1 cursor volts 0.5 -0.5
    lager scope scope1 cursor off
    """
    if ctx.invoked_subcommand is not None:
        return
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "measure_cursor", netname=netname, mcu=mcu)


@cursor.command("time", context_settings={"ignore_unknown_options": True})
@click.argument("t1", type=float)
@click.argument("t2", type=float)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def cursor_time(ctx, t1, t2, box, mcu):
    """Place the two time cursors, in seconds from the trigger

    Reports the interval between them, its reciprocal as a frequency, and the
    voltage of the trace under each -- so a pair placed a cycle apart reads
    the frequency off directly.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "set_cursor", netname=netname, mcu=mcu,
                 time={"1": t1, "2": t2})
    # Placing and reading are one command, because a cursor you cannot read
    # is only half of what was asked for.
    _run_backend(ctx, box_ip, "measure_cursor", netname=netname, mcu=mcu)


@cursor.command("volts", context_settings={"ignore_unknown_options": True})
@click.argument("v1", type=float)
@click.argument("v2", type=float)
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def cursor_volts(ctx, v1, v2, box, mcu):
    """Place the two voltage cursors, in volts at the probe tip"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "set_cursor", netname=netname, mcu=mcu,
                 volts={"1": v1, "2": v2})
    _run_backend(ctx, box_ip, "measure_cursor", netname=netname, mcu=mcu)


@cursor.command("off")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def cursor_off(ctx, box, mcu):
    """Clear both pairs, and stop the web UI drawing them"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)
    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets
    _run_backend(ctx, box_ip, "clear_cursor", netname=netname, mcu=mcu)


@cursor.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
@click.option("--x", required=False, type=click.FLOAT, help="Cursor A x coordinate")
@click.option("--y", required=False, type=click.FLOAT, help="Cursor A y coordinate")
def set_a(ctx, box, mcu, x, y):
    """Set cursor A on the instrument display (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    data = {
        "action": "set_a",
        "mcu": mcu,
        "params": {
            "netname": netname,
            "x": x,
            "y": y,
        }
    }

    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


@cursor.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
@click.option("--x", required=False, type=click.FLOAT, help="Cursor B x coordinate")
@click.option("--y", required=False, type=click.FLOAT, help="Cursor B y coordinate")
def set_b(ctx, box, mcu, x, y):
    """Set cursor B on the instrument display (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    data = {
        "action": "set_b",
        "mcu": mcu,
        "params": {
            "netname": netname,
            "x": x,
            "y": y,
        }
    }

    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


@cursor.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
@click.option("--x", required=False, type=click.FLOAT, help="Relative x movement (delta)")
@click.option("--y", required=False, type=click.FLOAT, help="Relative y movement (delta)")
def move_a(ctx, box, mcu, x, y):
    """Move display cursor A by a relative offset (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    data = {
        "action": "move_a",
        "mcu": mcu,
        "params": {
            "netname": netname,
            "del_x": x,
            "del_y": y,
        }
    }

    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


@cursor.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
@click.option("--x", required=False, type=click.FLOAT, help="Relative x movement (delta)")
@click.option("--y", required=False, type=click.FLOAT, help="Relative y movement (delta)")
def move_b(ctx, box, mcu, x, y):
    """Move display cursor B by a relative offset (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    data = {
        "action": "move_b",
        "mcu": mcu,
        "params": {
            "netname": netname,
            "del_x": x,
            "del_y": y,
        }
    }

    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


@cursor.command()
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--mcu", required=False)
def hide(ctx, box, mcu):
    """Hide the instrument display cursors (Rigol only)"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    data = {
        "action": "hide_cursor",
        "mcu": mcu,
        "params": {
            "netname": netname,
        }
    }

    run_python_internal(
        ctx,
        get_impl_path("scope.py"),
        box_ip,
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


# ---------- STREAMING COMMANDS ----------

@scope.group()
def stream():
    """Stream oscilloscope data"""
    pass


CAPTURE_MODE_CHOICES = click.Choice(("auto", "normal", "single"))
COUPLING_STREAM_CHOICES = click.Choice(("dc", "ac"))
TRIGGER_SLOPE_CHOICES = click.Choice(("rising", "falling", "either"))
# A to D: a four-channel scope streams all of them; a two-channel PicoScope
# refuses C and D with its own message.
CHANNEL_CHOICES = click.Choice(("A", "B", "C", "D", "1", "2", "3", "4"))


def _run_stream_script(ctx, box_ip: str, data: dict, stderr: list | None = None,
                       timeout: int = 0):
    """Run scope_stream.py on the box; return (exit code, its stdout).

    Stdout is held back so the caller can add the viewer link after it.
    Stderr passes straight through, or is collected into ``stderr`` (a list
    of text chunks) when one is given.
    """
    def collect(datatype, content, held):
        # Bytes until the end: a chunk can split a character such as the µ
        # in µs/div, and decoding chunk by chunk dropped it.
        held = bytearray() if held is None else held
        if datatype == StreamDatatypes.EXIT:
            return True, (normalize_exit_code(content), held.decode("utf-8", errors="replace"))
        if datatype == StreamDatatypes.STDOUT:
            held += content
        elif datatype == StreamDatatypes.STDERR:
            text = content.decode("utf-8", errors="ignore")
            if stderr is None:
                click.echo(text, nl=False, err=True)
            else:
                stderr.append(text)
        elif datatype == StreamDatatypes.OUTPUT:
            click.echo(content)
        return False, held

    result = run_python_internal(
        ctx,
        get_impl_path("scope_stream.py"),
        box_ip,
        env=(f"LAGER_COMMAND_DATA={json.dumps(data)}",),
        passenv=(),
        kill=False,
        download=(),
        allow_overwrite=False,
        signum="SIGTERM",
        timeout=timeout,
        detach=False,
        port=(),
        org=None,
        args=(),
        callback=collect,
    )
    # No exit code means the stream ended early, which is no success.
    return result if isinstance(result, tuple) else (1, "")


def _run_stream_json(ctx, box_ip: str, data: dict, timeout: int = 0) -> dict:
    """Run scope_stream.py in JSON mode; return its result, or die.

    The script prints one JSON line on stdout: the result, or
    ``{"status": "error", "message", "exit_code", "hint"}``. That error
    becomes the error envelope here, with the hint in ``fixes``. Any other
    stderr line the script writes becomes a JSON warning.
    """
    from ... import exit_codes
    from ...errors import die
    from ...output import warn

    data["params"]["json_output"] = True
    err: list = []
    code, out = _run_stream_script(ctx, box_ip, data, stderr=err, timeout=timeout)
    result = None
    for line in reversed(out.splitlines()):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            result = parsed
            break
    notes = [line.strip() for line in "".join(err).splitlines() if line.strip()]

    if code == 0 and result is not None and result.get("status") != "error":
        for note in notes:
            warn(note)
        return result

    if result is not None and result.get("status") == "error":
        problem = str(result.get("message") or "the scope stream command failed")
        hint = result.get("hint")
        status = result.get("exit_code") or code
        cause = None
    else:
        # No error line: a crash, or a script that predates the protocol.
        problem = (notes[-1] if notes else "the scope stream command printed no result")
        if problem.startswith("Error: "):
            problem = problem[len("Error: "):]
        hint = None
        status = code
        cause = "\n".join(notes[:-1]) or None
    if status not in exit_codes.NAMES:
        status = exit_codes.FAILURE
    die(problem, cause=cause, fixes=[hint] if hint else None, exit_code=status)


def _stream_json_mode() -> bool:
    """JSON output for the stream subcommands that have no --json of their own."""
    from ...output import errors_as_json
    return errors_as_json()


def _scope_url(box_ip: str, port: int = 9000) -> str:
    """The web UI's address, without any sign-in token.

    Print it with :func:`_display_url`, which adds the token only when the
    output goes to a terminal; open it with :func:`_viewer_url`.
    """
    return f"http://{box_ip}:{port}/scope"


def _scope_label(box, box_ip: str) -> str:
    return box if box is not None else box_ip


def _scope_link_note(ctx, gate, box, box_ip: str) -> bool:
    netname = getattr(ctx.obj, "netname", None) or "[NET_NAME]"
    label = _scope_label(box, box_ip)
    web = f"lager scope {netname} stream web --box {label}"
    return _gated_link_note(gate, label, refresh=web, opener=web)


@stream.command("start")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--channel", "-c", type=CHANNEL_CHOICES, default=None,
              help="Channel to enable: A to D or 1 to 4 (default: the net's own channel, else A)")
@click.option("--volts-per-div", "-v", type=float, default=1.0, help="Vertical scale in volts per division (default: 1.0V/div)")
@click.option("--time-per-div", "-t", type=float, default=0.001, help="Horizontal scale in seconds per division (default: 1ms/div)")
@click.option("--trigger-level", type=float, default=0.0, help="Trigger threshold voltage (default: 0V)")
@click.option("--trigger-slope", type=TRIGGER_SLOPE_CHOICES, default="rising", help="Trigger edge direction (rising, falling, or either)")
@click.option("--capture-mode", type=CAPTURE_MODE_CHOICES, default="auto", help="Triggering mode (auto, normal, or single)")
@click.option("--coupling", type=COUPLING_STREAM_CHOICES, default="dc", help="Input coupling type (dc or ac)")
@click.option("--quiet", "-q", is_flag=True, help="Minimal output")
@click.option("--json", "json_output", is_flag=True, default=json_flag_default, help="JSON output format")
@click.option("--verbose", is_flag=True, help="Verbose debugging output")
def stream_start(ctx, box, channel, volts_per_div, time_per_div, trigger_level, trigger_slope, capture_mode, coupling, quiet, json_output, verbose):
    """
    Start oscilloscope streaming with web visualization.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    # Validate scale and timebase ranges
    _validate_scale(ctx, volts_per_div)
    _validate_timebase(ctx, time_per_div)

    # Validate net and check that a daemon drives it
    net_info = _validate_scope_net(ctx, box_ip, netname)
    if net_info is None:
        return  # Error already displayed with available nets

    instrument = net_info.get("instrument", "")
    if not _is_daemon_scope(instrument):
        click.secho(f"Error: '{netname}' is a {instrument or 'scope of unknown make'}, "
                    "which no oscilloscope daemon drives, so it cannot stream.",
                    fg="red", err=True)
        ctx.exit(1)

    data = {
        "action": "stream_start",
        "params": {
            "netname": netname,
            "channel": channel or _net_channel(net_info) or "A",
            "volts_per_div": volts_per_div,
            "time_per_div": time_per_div,
            "trigger_level": trigger_level,
            "trigger_slope": trigger_slope,
            "capture_mode": capture_mode,
            "coupling": coupling,
            "quiet": quiet,
            "json_output": json_output,
            "verbose": verbose,
        }
    }

    if json_output:
        from ...output import emit
        result = _run_stream_json(ctx, box_ip, data)
        # JSON output never carries the sign-in token, even with a local --json.
        result["visualization_url"] = _scope_url(box_ip)
        if _gated_token(box_ip)[0]:
            result["sign_in"] = "required"
        emit(result, local_json=True)
        return

    code, output = _run_stream_script(ctx, box_ip, data)
    if code != 0:
        click.echo(output, nl=False)
        ctx.exit(code)

    gate = _gated_token(box_ip)
    url = _display_url(_scope_url(box_ip), gate)
    click.echo(output, nl=False)
    if not quiet:
        click.echo("Visualization:")
        # On a line of its own so a triple-click copies the link and nothing else.
        click.echo(url)
        _scope_link_note(ctx, gate, box, box_ip)
        click.echo()
        click.echo(f"To stop streaming: lager scope {netname} stream stop "
                   f"--box {_scope_label(box, box_ip)}")


@stream.command("stop")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def stream_stop(ctx, box):
    """Stop oscilloscope streaming acquisition"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    data = {
        "action": "stream_stop",
        "params": {
            "netname": netname,
        }
    }

    if _stream_json_mode():
        from ...output import emit
        emit({"netname": netname, **_run_stream_json(ctx, box_ip, data)}, local_json=True)
        return

    run_python_internal(
        ctx,
        get_impl_path("scope_stream.py"),
        box_ip,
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


@stream.command("status")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
def stream_status(ctx, box):
    """Check oscilloscope streaming daemon status"""
    box_ip = _resolve_box(ctx, box)

    # The net, when one is given, picks the daemon: a Rigol has its own.
    netname = getattr(ctx.obj, "netname", None)
    data = {
        "action": "stream_status",
        "params": {"netname": netname} if netname else {}
    }

    if _stream_json_mode():
        from ...output import emit
        result = _run_stream_json(ctx, box_ip, data)
        if netname:
            result = {"netname": netname, **result}
        emit(result, local_json=True)
        return

    run_python_internal(
        ctx,
        get_impl_path("scope_stream.py"),
        box_ip,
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


@stream.command("web")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--port", type=int, default=9000, help="Box HTTP server port")
def stream_web(ctx, box, port):
    """Open the oscilloscope UI in a web browser"""
    box_ip = _resolve_box(ctx, box)

    # Port 9000 is the box HTTP server, the same port every other net uses.
    # The UI opens its own capture stream, so there is nothing to start first.
    gate = _gated_token(box_ip)
    base = _scope_url(box_ip, port)
    withheld = _token_withheld(gate)

    click.secho("Opening the oscilloscope UI in your browser:", fg="green")
    click.echo(_display_url(base, gate))
    if not withheld:
        # A withheld token's note would only say to run this command.
        _scope_link_note(ctx, gate, box, box_ip)

    _open_in_browser(_viewer_url(base, gate), shown=not withheld)


@stream.command("capture")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--output", "-o", type=click.Path(), default="scope_data.csv", help="CSV output file path (default: scope_data.csv)")
@click.option("--duration", "-d", type=float, default=1.0, help="Capture duration in seconds (default: 1.0)")
@click.option("--samples", "-n", type=int, default=None, help="Maximum number of samples to capture (optional)")
@click.option("--quiet", "-q", is_flag=True, help="Minimal output")
@click.option("--json", "json_output", is_flag=True, default=json_flag_default, help="JSON output format")
@click.option("--verbose", is_flag=True, help="Verbose debugging output")
def stream_capture(ctx, box, output, duration, samples, quiet, json_output, verbose):
    """
    Capture oscilloscope waveform data to CSV file.
    """
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    # Validate duration and samples if provided
    _validate_duration(ctx, duration)
    if samples is not None:
        _validate_samples(ctx, samples)

    if _validate_scope_net(ctx, box_ip, netname) is None:
        return  # Error already displayed with available nets

    from ..box._ssh import resolve_box_user
    data = {
        "action": "stream_capture",
        "params": {
            "netname": netname,
            "output": output,
            "duration": duration,
            "samples": samples,
            "quiet": quiet,
            "json_output": json_output,
            "verbose": verbose,
            # The script prints the copy command, because only it knows
            # where a relative --output ends up on the box.
            "scp_host": f"{resolve_box_user(box_ip)}@{box_ip}",
        }
    }

    if json_output:
        from ...output import emit
        emit({"netname": netname, **_run_stream_json(
            ctx, box_ip, data, timeout=int(duration * 2 + 30) if duration else 60)},
            local_json=True)
        return

    # The file stays on the box: DirectHTTPSession has no download.
    run_python_internal(
        ctx,
        get_impl_path("scope_stream.py"),
        box_ip,
        env=(f"LAGER_COMMAND_DATA={json.dumps(data)}",),
        passenv=(),
        kill=False,
        download=(),  # Disabled - DirectHTTPSession doesn't support download
        allow_overwrite=True,
        signum="SIGTERM",
        timeout=int(duration * 2 + 30) if duration else 60,
        detach=False,
        port=(),
        org=None,
        args=(),
    )


@stream.command("config")
@click.pass_context
@click.option("--box", required=False, help="Lager Box name or IP")
@click.option("--channel", "-c", type=CHANNEL_CHOICES, help="Channel to configure")
@click.option("--volts-per-div", "-v", type=float, help="Volts per division")
@click.option("--time-per-div", "-t", type=float, help="Time per division (seconds)")
@click.option("--trigger-level", type=float, help="Trigger level (volts)")
@click.option("--trigger-source", type=CHANNEL_CHOICES, help="Trigger source channel")
@click.option("--trigger-slope", type=TRIGGER_SLOPE_CHOICES, help="Trigger slope")
@click.option("--capture-mode", type=CAPTURE_MODE_CHOICES, help="Capture mode")
@click.option("--coupling", type=COUPLING_STREAM_CHOICES, help="Input coupling")
@click.option("--enable/--disable", default=None, help="Enable or disable channel")
def stream_config(ctx, box, channel, volts_per_div, time_per_div, trigger_level, trigger_source, trigger_slope, capture_mode, coupling, enable):
    """Configure oscilloscope streaming settings"""
    box_ip = _resolve_box(ctx, box)
    netname = _require_netname(ctx)

    net_info = _validate_scope_net(ctx, box_ip, netname)
    if net_info is None:
        return  # Error already displayed with available nets

    settings = (volts_per_div, time_per_div, trigger_level, trigger_source,
                trigger_slope, capture_mode, coupling, enable)
    if all(value is None for value in settings):
        from ...errors import die
        from ... import exit_codes
        die("give at least one setting to change, e.g. --volts-per-div 0.5",
            exit_code=exit_codes.USAGE)
    # The box script refuses a per-channel setting without a channel; the
    # default is the channel `stream start` enables.
    if channel is None and (volts_per_div is not None or coupling is not None
                            or enable is not None):
        channel = _net_channel(net_info) or "A"

    # Build config dict with only provided options
    config_params = {"netname": netname}
    if channel is not None:
        config_params["channel"] = channel
    if volts_per_div is not None:
        config_params["volts_per_div"] = volts_per_div
    if time_per_div is not None:
        config_params["time_per_div"] = time_per_div
    if trigger_level is not None:
        config_params["trigger_level"] = trigger_level
    if trigger_source is not None:
        config_params["trigger_source"] = trigger_source
    if trigger_slope is not None:
        config_params["trigger_slope"] = trigger_slope
    if capture_mode is not None:
        config_params["capture_mode"] = capture_mode
    if coupling is not None:
        config_params["coupling"] = coupling
    if enable is not None:
        config_params["enable"] = enable

    data = {
        "action": "stream_config",
        "params": config_params,
    }

    if _stream_json_mode():
        from ...output import emit
        emit({"netname": netname, **_run_stream_json(ctx, box_ip, data)}, local_json=True)
        return

    run_python_internal(
        ctx,
        get_impl_path("scope_stream.py"),
        box_ip,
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
