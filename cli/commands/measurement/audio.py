# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Audio (microphone) commands: listen to a device and check it makes noise.

Usage:
    lager audio                                   -> lists audio nets
    lager audio NET level [--band 150-300]        -> RMS / peak / band level, dominant frequency
    lager audio NET noise-floor [--band 150-300]  -> the idle level, for use as a baseline
    lager audio NET detect --baseline-dbfs -70    -> exit 0 if sound is present, 1 if not
    lager audio NET wait-for-sound --threshold-dbfs -50
    lager audio NET wait-for-silence --threshold-dbfs -50
    lager audio NET spectrum --duration 3         -> the strongest tones and their levels
    lager audio NET spectrogram --out clip.png    -> a picture of frequency over time
    lager audio NET record --duration 5 --out clip.wav

Levels are dBFS against 16-bit full scale. A vibration motor's hum shows in a
narrow band long before it moves the room's overall level, so give --band.
"""
from __future__ import annotations

import base64
import json
import re

import click

from ...context import get_default_net
from ...core.net_group import NetGroup
from ...core.param_types import FINITE_FLOAT, FiniteFloatRange
from ...core.net_helpers import (
    reply_object,
    NET_ROLES,
    display_nets,
    post_net_command,
    resolve_box,
    resolve_box_locked,
)
from ...output import json_flag_default

AUDIO_ROLE = NET_ROLES["audio"]  # "audio"

# The box answers within the capture time plus a little; the client waits that
# long plus this margin (the same shape as the watt-meter integration window).
HTTP_MARGIN_S = 15.0

_BAND = re.compile(r"\s*([0-9]*\.?[0-9]+)\s*[-,:]\s*([0-9]*\.?[0-9]+)\s*(?:hz)?\s*", re.IGNORECASE)


def _band_callback(ctx, param, value):
    if value is None:
        return None
    match = _BAND.fullmatch(value)
    if not match:
        raise click.BadParameter("use LOW-HIGH in Hz, for example 150-300")
    lo, hi = float(match.group(1)), float(match.group(2))
    if hi <= lo:
        raise click.BadParameter("the high edge must be above the low edge")
    return [lo, hi]


def _band_option(f):
    return click.option(
        "--band", callback=_band_callback, metavar="LOW-HIGH",
        help="Look at one frequency range in Hz, e.g. 150-300")(f)


def _threshold_options(f):
    for option in reversed([
        click.option("--threshold-dbfs", type=FINITE_FLOAT,
                     help="Absolute threshold in dBFS"),
        click.option("--baseline-dbfs", type=FINITE_FLOAT,
                     help="Idle level from `noise-floor`; the threshold is this plus --margin-db"),
        click.option("--margin-db", type=FINITE_FLOAT,
                     help="dB above --baseline-dbfs that counts as sound (default 10)"),
    ]):
        f = option(f)
    return f


def _common(f):
    f = click.option("--json", "as_json", is_flag=True, default=json_flag_default,
                     help="Emit a machine-readable JSON object instead of formatted text")(f)
    f = click.option("--box", required=False, help="Lager Box name or IP")(f)
    return f


def _run(ctx, box, action, as_json, http_timeout, unknown_means_old_box=False, **params):
    """Send *action* for the group's net and return the box's reply."""
    netname = getattr(ctx.obj, "netname", None)
    if not netname:
        raise click.UsageError("NET_NAME required for audio command.")
    netname = netname.strip()
    if box is None:
        box = ctx.obj.box
    resolved_box = resolve_box_locked(ctx, box, "audio")
    params = {k: v for k, v in params.items() if v is not None}
    return netname, post_net_command(
        ctx, resolved_box, netname, action, role=AUDIO_ROLE, quiet=True,
        http_timeout=http_timeout, unknown_means_old_box=unknown_means_old_box, **params)


def _emit(netname, action, result, as_json, color="green"):
    if as_json:
        out = {"netname": netname, "action": action}
        out.update({k: v for k, v in result.items() if k not in ("success", "warnings")})
        click.echo(json.dumps(out))
    elif result.get("message"):
        click.secho(result["message"], fg=color)


# ---------- CLI ----------

@click.group(cls=NetGroup, invoke_without_command=True,
             help="Listen through a microphone net and check a device makes noise")
@click.argument("netname", required=False, metavar="[NET_NAME]")
@click.option("--box", required=False, help="Lager Box name or IP")
@click.pass_context
def audio(ctx, netname, box):
    """Top-level audio command: stores the net and optional box."""
    if ctx.obj is None:
        class _Obj:
            pass
        ctx.obj = _Obj()

    if netname is None:
        netname = get_default_net(ctx, "audio")

    setattr(ctx.obj, "netname", netname)
    setattr(ctx.obj, "box", box)

    if ctx.invoked_subcommand is None:
        # Listing only reads saved nets, so it proceeds under another holder's lock.
        resolved_box = resolve_box(ctx, box, read_only=True)
        display_nets(ctx, resolved_box, None, AUDIO_ROLE, "audio")


audio.net_examples = [
    "lager audio mic1 level --band 150-300 --box <BOX>",
    "lager audio mic1 noise-floor --band 150-300 --box <BOX>",
    "lager audio mic1 detect --band 150-300 --baseline-dbfs -70 --box <BOX>",
    "lager audio mic1 spectrum --band 50-5000 --box <BOX>",
    "lager audio mic1 spectrogram --out fan.png --box <BOX>",
    "lager audio mic1 record --duration 5 --out clip.wav --box <BOX>",
    "lager audio --box <BOX>                (list audio nets)",
]


@audio.command("level", help="Listen and report RMS, peak, band level and dominant frequency")
@click.option("--duration", type=FiniteFloatRange(0.1, 60), default=1.0, show_default=True,
              help="Seconds to listen (0.1 to 60)")
@_band_option
@_common
@click.pass_context
def level_cmd(ctx, duration, band, box, as_json):
    netname, result = _run(ctx, box, "level", as_json, duration + HTTP_MARGIN_S,
                           duration=duration, band=band)
    _emit(netname, "level", result, as_json)


@audio.command("noise-floor",
               help="Measure the idle level (device off) to use as --baseline-dbfs")
@click.option("--duration", type=FiniteFloatRange(0.1, 60), default=1.0, show_default=True,
              help="Seconds to listen (0.1 to 60)")
@_band_option
@_common
@click.pass_context
def noise_floor_cmd(ctx, duration, band, box, as_json):
    netname, result = _run(ctx, box, "noise-floor", as_json, duration + HTTP_MARGIN_S,
                           duration=duration, band=band)
    _emit(netname, "noise-floor", result, as_json)


@audio.command("detect",
               help="Exit 0 if the level is over the threshold, 1 if it is not")
@click.option("--duration", type=FiniteFloatRange(0.1, 60), default=1.0, show_default=True,
              help="Seconds to listen (0.1 to 60)")
@_band_option
@_threshold_options
@_common
@click.pass_context
def detect_cmd(ctx, duration, band, threshold_dbfs, baseline_dbfs, margin_db, box, as_json):
    netname, result = _run(ctx, box, "detect", as_json, duration + HTTP_MARGIN_S,
                           duration=duration, band=band, threshold_dbfs=threshold_dbfs,
                           baseline_dbfs=baseline_dbfs, margin_db=margin_db)
    present = bool(reply_object(result, "detect", netname).get("present"))
    _emit(netname, "detect", result, as_json, color="green" if present else "yellow")
    if not present:
        ctx.exit(1)


def _wait_command(name, action, what):
    @audio.command(name, help="Listen until %s, exit 1 if the timeout passes first" % what)
    @click.option("--timeout", type=FiniteFloatRange(0.1, 60), default=5.0, show_default=True,
                  help="Seconds to wait (0.1 to 60)")
    @_band_option
    @_threshold_options
    @_common
    @click.pass_context
    def command(ctx, timeout, band, threshold_dbfs, baseline_dbfs, margin_db, box, as_json):
        netname, result = _run(ctx, box, action, as_json, timeout + HTTP_MARGIN_S,
                               timeout=timeout, band=band, threshold_dbfs=threshold_dbfs,
                               baseline_dbfs=baseline_dbfs, margin_db=margin_db)
        met = bool(reply_object(result, action, netname).get("met"))
        _emit(netname, action, result, as_json, color="green" if met else "yellow")
        if not met:
            ctx.exit(1)

    return command


wait_for_sound_cmd = _wait_command("wait-for-sound", "wait-for-sound", "sound is heard")
wait_for_silence_cmd = _wait_command("wait-for-silence", "wait-for-silence", "it goes quiet")


@audio.command("spectrum", help="List the strongest tones and their levels")
@click.option("--duration", type=FiniteFloatRange(0.1, 60), default=3.0, show_default=True,
              help="Seconds to listen (0.1 to 60)")
@click.option("--peaks", type=click.IntRange(1, 100), default=10, show_default=True,
              help="Most tones to list (1 to 100)")
@_band_option
@_common
@click.pass_context
def spectrum_cmd(ctx, duration, peaks, band, box, as_json):
    netname, result = _run(ctx, box, "spectrum", as_json, duration + HTTP_MARGIN_S,
                           unknown_means_old_box=True, duration=duration, peaks=peaks, band=band)
    _emit(netname, "spectrum", result, as_json)


@audio.command("spectrogram",
               help="Save a PNG of frequency over time (up to 30 seconds)")
@click.option("--duration", type=FiniteFloatRange(0.1, 30), default=3.0, show_default=True,
              help="Seconds to record (0.1 to 30)")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, writable=True),
              help="File to write [default: NET_NAME.png]")
@_band_option
@_common
@click.pass_context
def spectrogram_cmd(ctx, duration, out_path, band, box, as_json):
    netname, result = _run(ctx, box, "spectrogram", as_json, duration + HTTP_MARGIN_S,
                           unknown_means_old_box=True, duration=duration, band=band)
    value = reply_object(result, "spectrogram", netname)
    png = base64.b64decode(value.get("png_base64", ""))
    if not png:
        raise click.ClickException("The box returned no image.")
    out_path = out_path or "%s.png" % netname
    with open(out_path, "wb") as f:
        f.write(png)
    if as_json:
        click.echo(json.dumps({
            "netname": netname, "action": "spectrogram", "path": out_path, "bytes": len(png),
            "duration_s": value.get("duration_s"), "band_hz": value.get("band_hz"),
            "scale_dbfs": value.get("scale_dbfs"),
        }))
    else:
        click.secho("Saved a spectrogram of %.1f s to %s (%d bytes)"
                    % (value.get("duration_s") or 0.0, out_path, len(png)), fg="green")


@audio.command("record", help="Record a mono 48 kHz WAV file (up to 30 seconds)")
@click.option("--duration", type=FiniteFloatRange(0.1, 30), default=3.0, show_default=True,
              help="Seconds to record (0.1 to 30)")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, writable=True),
              help="File to write [default: NET_NAME.wav]")
@_common
@click.pass_context
def record_cmd(ctx, duration, out_path, box, as_json):
    netname, result = _run(ctx, box, "record", as_json, duration + HTTP_MARGIN_S,
                           duration=duration)
    value = reply_object(result, "record", netname)
    wav = base64.b64decode(value.get("wav_base64", ""))
    if not wav:
        raise click.ClickException("The box returned no audio.")
    out_path = out_path or "%s.wav" % netname
    with open(out_path, "wb") as f:
        f.write(wav)
    if as_json:
        click.echo(json.dumps({
            "netname": netname, "action": "record", "path": out_path,
            "bytes": len(wav), "duration_s": value.get("duration_s"),
            "sample_rate": value.get("sample_rate"),
        }))
    else:
        click.secho("Saved %.1f s to %s (%d bytes)"
                    % (value.get("duration_s") or 0.0, out_path, len(wav)), fg="green")
