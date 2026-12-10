# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
lager.automation.webcam.controls

Camera modes, camera controls and the picture transforms the webcam
streamer applies, as plain functions.

The streamer (the script ``service.py`` generates for each stream) loads this
file by path rather than importing the ``lager`` package, so it must stay
standalone: the standard library and numpy only, never ``lager`` or cv2.
That also keeps it testable without a camera.

Cameras differ a great deal -- some have no exposure control, some call it
by another name -- so everything here reports what the camera has, and the
viewer page shows only that.
"""

import math
import re
import subprocess

V4L2_TIMEOUT = 3

# Logical control -> the V4L2 names cameras use for it, newest first. Only
# these can be set through the streamer; anything else a camera offers is
# left alone.
CONTROL_NAMES = {
    "exposure_auto": ("auto_exposure", "exposure_auto"),
    "exposure": ("exposure_time_absolute", "exposure_absolute"),
    "gain": ("gain",),
    "white_balance_auto": ("white_balance_automatic", "white_balance_temperature_auto"),
    "white_balance_temperature": ("white_balance_temperature",),
    "focus_auto": ("focus_automatic_continuous", "focus_auto"),
    "focus": ("focus_absolute",),
    "brightness": ("brightness",),
    "contrast": ("contrast",),
    "saturation": ("saturation",),
    "hue": ("hue",),
    "gamma": ("gamma",),
    "sharpness": ("sharpness",),
    "backlight_compensation": ("backlight_compensation",),
    "power_line_frequency": ("power_line_frequency",),
}
# The auto switches, each with the value it takes over. A switch takes a
# bool, and is written before any value: a camera ignores an exposure time,
# color temperature or focus distance written while its auto is on.
SWITCHES = {
    "exposure_auto": "exposure",
    "white_balance_auto": "white_balance_temperature",
    "focus_auto": "focus",
}
# UVC's values for auto_exposure / exposure_auto.
EXPOSURE_MANUAL = 1
EXPOSURE_AUTO = 3

ROTATIONS = (0, 90, 180, 270)
VIEW_DEFAULTS = {"pan_x": 0.5, "pan_y": 0.5, "rotate": 0, "flip_h": False, "flip_v": False}
DEFAULT_MODE = {"width": 640, "height": 480, "fps": 30}
ZOOM_MIN = 1.0
ZOOM_MAX = 4.0
# What a view request may carry (see plan_view).
VIEW_FIELDS = ("zoom", "zoom_by", "x", "y", "dx", "dy", "region",
               "rotate", "flip_h", "flip_v", "reset")
# A still's long edge, in pixels, is never scaled below this.
MAX_SIZE_MIN = 16


# --list-ctrls-menus is --list-ctrls plus the items under each menu control.
LIST_CONTROLS = "--list-ctrls-menus"


def _v4l2(device, *args, run=subprocess.run):
    """stdout of one v4l2-ctl call, or '' if it failed or is not installed."""
    try:
        result = run(["v4l2-ctl", "-d", device, *args],
                     capture_output=True, text=True, timeout=V4L2_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


# ---------- modes ----------

_FORMAT = re.compile(r"^\s*\[\d+\]:\s*'(\w+)'")
_SIZE = re.compile(r"^\s*Size:\s*Discrete\s+(\d+)x(\d+)")
_INTERVAL = re.compile(r"^\s*Interval:\s*Discrete\s+[\d.]+s\s+\(([\d.]+)\s*fps\)")


def parse_modes(text):
    """The MJPEG sizes and frame rates in ``v4l2-ctl --list-formats-ext`` output.

    Only MJPEG: the streamer always asks for it, because an uncompressed
    format leaves no USB 2.0 bandwidth for a second camera on the bus.
    Returns ``[{"width", "height", "fps": [..]}]``, largest first, frame
    rates fastest first.
    """
    sizes = {}
    fmt = None
    size = None
    for line in text.splitlines():
        match = _FORMAT.match(line)
        if match:
            fmt = match.group(1)
            size = None
            continue
        if fmt != "MJPG":
            continue
        match = _SIZE.match(line)
        if match:
            size = (int(match.group(1)), int(match.group(2)))
            sizes.setdefault(size, set())
            continue
        match = _INTERVAL.match(line)
        if match and size:
            fps = float(match.group(1))
            sizes[size].add(int(fps) if fps.is_integer() else round(fps, 2))
    modes = [{"width": w, "height": h, "fps": sorted(rates, reverse=True)}
             for (w, h), rates in sizes.items() if rates]
    return sorted(modes, key=lambda m: (m["width"] * m["height"], m["width"]), reverse=True)


def list_modes(device, run=subprocess.run):
    return parse_modes(_v4l2(device, "--list-formats-ext", run=run))


def largest_mode(modes):
    """The biggest size in ``list_modes`` output at its slowest frame rate, or None.

    The slowest rate, because this is for one still: it needs the least USB
    bandwidth, and a camera exposes longer at it in poor light.
    """
    if not modes:
        return None
    best = max(modes, key=lambda m: (m["width"] * m["height"], m["width"]))
    return {"width": best["width"], "height": best["height"], "fps": min(best["fps"])}


def valid_mode(modes, width, height, fps):
    """True when the camera lists this size at this frame rate.

    An empty list (no v4l2-ctl, or a camera that reports nothing) accepts any
    mode: the capture loop falls back if the camera refuses it.
    """
    if not modes:
        return True
    return any(m["width"] == width and m["height"] == height and fps in m["fps"]
               for m in modes)


# ---------- controls ----------

_CONTROL = re.compile(r"^\s*(\w+)\s+0x[0-9a-fA-F]+\s+\((\w+)\)\s*:\s*(.*)$")
_MENU_ITEM = re.compile(r"^\s*(\d+):\s*(.*?)\s*$")


def parse_controls(text):
    """``v4l2-ctl --list-ctrls[-menus]`` output as {name: {"type", "min", ...}}.

    A menu control's items, which ``--list-ctrls-menus`` prints under it,
    are kept as ``"menu": {value: label}``. Flags other than ``inactive``
    (newer kernels print bits older v4l2-ctl cannot name, as hex) are ignored.
    """
    controls = {}
    menu = None
    for line in text.splitlines():
        match = _CONTROL.match(line)
        if not match:
            item = _MENU_ITEM.match(line)
            if item and menu is not None:
                menu[int(item.group(1))] = item.group(2)
            continue
        name, kind, rest = match.groups()
        entry = {"type": kind, "inactive": False}
        for key, value in re.findall(r"(\w+)=(\S+)", rest):
            if key == "flags":
                entry["inactive"] = "inactive" in value.split(",")
                continue
            try:
                entry[key] = int(value)
            except ValueError:
                entry[key] = value
        menu = entry["menu"] = {} if kind in ("menu", "intmenu") else None
        if menu is None:
            del entry["menu"]
        controls[name] = entry
    return controls


def _find(controls, logical):
    for name in CONTROL_NAMES[logical]:
        if name in controls:
            return name, controls[name]
    return None, None


def _is_on(logical, entry):
    """Whether a switch is on, from its control's current value."""
    if logical == "exposure_auto":
        return entry.get("value") != EXPOSURE_MANUAL
    return bool(entry.get("value"))


def read_controls(device, run=subprocess.run):
    """The camera's controls, parsed, from one v4l2-ctl call."""
    return parse_controls(_v4l2(device, LIST_CONTROLS, run=run))


def describe_controls(device, run=subprocess.run, controls=None):
    """The controls this camera has, as the viewer page shows them.

    Returns {logical: {"value", "min", "max", "step", "default"}}, with a key
    only for what the camera has. A value that one of SWITCHES takes over
    carries ``auto``: True or False, or None when the camera has the value
    but no auto mode to switch. A menu control carries ``options``, a list
    of {"value", "label"}. The switches themselves are reported through the
    value they govern, never on their own.
    """
    if controls is None:
        controls = read_controls(device, run=run)
    out = {}
    for logical in CONTROL_NAMES:
        if logical in SWITCHES:
            continue
        _name, entry = _find(controls, logical)
        if not entry:
            continue
        desc = {key: entry.get(key) for key in ("value", "min", "max", "default")}
        desc["step"] = entry.get("step", 1)
        if "menu" in entry:
            desc["options"] = [{"value": v, "label": label}
                               for v, label in sorted(entry["menu"].items())]
        out[logical] = desc
    for switch, governed in SWITCHES.items():
        if governed in out:
            _name, entry = _find(controls, switch)
            out[governed]["auto"] = None if entry is None else _is_on(switch, entry)
    return out


def read_values(device, run=subprocess.run, controls=None):
    """{logical: value} for every control the camera has; switches as bools."""
    if controls is None:
        controls = read_controls(device, run=run)
    values = {}
    for logical in CONTROL_NAMES:
        _name, entry = _find(controls, logical)
        if entry is None or "value" not in entry:
            continue
        values[logical] = _is_on(logical, entry) if logical in SWITCHES else entry["value"]
    return values


def _coerce(logical, entry, value):
    """The value to write for ``logical``, or None if it is not one."""
    if logical == "exposure_auto":
        return EXPOSURE_AUTO if value else EXPOSURE_MANUAL
    if logical in SWITCHES:
        return 1 if value else 0
    if isinstance(value, bool):
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    if entry.get("menu"):
        return value if value in entry["menu"] else None
    return max(entry.get("min", value), min(entry.get("max", value), value))


def _write(device, logical, value, controls, run):
    if logical not in CONTROL_NAMES:
        return False
    name, entry = _find(controls, logical)
    if not name:
        return False
    value = _coerce(logical, entry, value)
    if value is None:
        return False
    try:
        result = run(["v4l2-ctl", "-d", device, "-c", f"{name}={value}"],
                     capture_output=True, text=True, timeout=V4L2_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def set_control(device, logical, value, run=subprocess.run, controls=None):
    """Set one of CONTROL_NAMES on the camera. True if the camera took it.

    A switch takes a bool. A number is clamped to the camera's range; a menu
    value must be one of the camera's items.
    """
    if logical not in CONTROL_NAMES:
        return False
    if controls is None:
        controls = read_controls(device, run=run)
    return _write(device, logical, value, controls, run)


def as_saved(controls, values):
    """``values`` as the camera keeps them: switches as bools, numbers
    clamped to the camera's range. A value the camera would refuse, or a
    control it lacks, is dropped."""
    saved = {}
    for logical, value in values.items():
        if logical not in CONTROL_NAMES:
            continue
        _name, entry = _find(controls, logical)
        if entry is None:
            continue
        if logical in SWITCHES:
            saved[logical] = bool(value)
            continue
        value = _coerce(logical, entry, value)
        if value is not None:
            saved[logical] = value
    return saved


def apply_controls(device, saved, run=subprocess.run):
    """Write the saved controls, switches first. {logical: True if taken}.

    A value whose switch is being turned on is not written: the camera
    would ignore it, and some refuse it. Unknown names are skipped.
    """
    controls = read_controls(device, run=run)
    taken = {}
    for logical in SWITCHES:
        if logical in saved:
            taken[logical] = _write(device, logical, saved[logical], controls, run)
    for logical in CONTROL_NAMES:
        if logical in SWITCHES or logical not in saved:
            continue
        switch = next((s for s, v in SWITCHES.items() if v == logical), None)
        if switch and saved.get(switch) is True:
            continue
        taken[logical] = _write(device, logical, saved[logical], controls, run)
    return taken


def lock_values(controls, overrides=None):
    """Every control's current value, with each auto switch turned off.

    The settings that make a camera's picture repeatable: no auto exposure,
    white balance or focus to drift between frames. ``overrides`` replaces
    any value; an unknown name raises ValueError.
    """
    overrides = dict(overrides or {})
    unknown = sorted(set(overrides) - set(CONTROL_NAMES))
    if unknown:
        raise ValueError("unknown control(s): " + ", ".join(unknown))
    values = {}
    for logical in CONTROL_NAMES:
        _name, entry = _find(controls, logical)
        if entry is None or "value" not in entry:
            continue
        values[logical] = False if logical in SWITCHES else entry["value"]
    values.update({k: v for k, v in overrides.items() if k in values})
    return values


def compare(wanted, actual):
    """{logical: {"wanted", "actual"}} and whether every one matches."""
    report = {k: {"wanted": v, "actual": actual.get(k)} for k, v in wanted.items()}
    return report, all(r["wanted"] == r["actual"] for r in report.values())


# ---------- the picture ----------

def merge_view(current, update):
    """``current`` with the valid fields of ``update`` applied.

    Pan is the centre of the zoomed region as a fraction of the picture
    (0.5, 0.5 is the middle). Rotation is clockwise, in quarter turns.
    """
    view = dict(VIEW_DEFAULTS)
    view.update(current or {})
    for key in ("pan_x", "pan_y"):
        if key in update:
            try:
                view[key] = max(0.0, min(1.0, float(update[key])))
            except (TypeError, ValueError):
                pass
    if update.get("rotate") in ROTATIONS:
        view["rotate"] = update["rotate"]
    for key in ("flip_h", "flip_v"):
        if isinstance(update.get(key), bool):
            view[key] = update[key]
    return view


def clamp_pan(zoom, pan_x, pan_y):
    """The pan nearest (pan_x, pan_y) that keeps the zoomed region in the picture."""
    if zoom <= 1.0:
        return 0.5, 0.5
    half = 0.5 / zoom
    return (max(half, min(1.0 - half, pan_x)), max(half, min(1.0 - half, pan_y)))


def crop_box(width, height, zoom, pan_x, pan_y):
    """(x1, y1, x2, y2) of the region a zoom and pan show, in pixels."""
    if zoom <= 1.0:
        return 0, 0, width, height
    pan_x, pan_y = clamp_pan(zoom, pan_x, pan_y)
    crop_w = max(1, int(width / zoom))
    crop_h = max(1, int(height / zoom))
    x1 = min(width - crop_w, max(0, int(round(pan_x * width - crop_w / 2))))
    y1 = min(height - crop_h, max(0, int(round(pan_y * height - crop_h / 2))))
    return x1, y1, x1 + crop_w, y1 + crop_h


def view_region(zoom, pan_x, pan_y):
    """(x1, y1, x2, y2) of what a zoom and pan show, as fractions of the picture."""
    if zoom <= 1.0:
        return 0.0, 0.0, 1.0, 1.0
    pan_x, pan_y = clamp_pan(zoom, pan_x, pan_y)
    half = 0.5 / zoom
    return pan_x - half, pan_y - half, pan_x + half, pan_y + half


def to_oriented(u, v, rotate, flip_h, flip_v):
    """Where a point of the camera's frame is in the picture ``orient`` makes.

    Both are fractions: (0, 0) is the top left, (1, 1) the bottom right.
    """
    turns = (rotate // 90) % 4
    x, y = ((u, v), (1 - v, u), (1 - u, 1 - v), (v, 1 - u))[turns]
    return (1 - x if flip_h else x), (1 - y if flip_v else y)


def to_camera(x, y, rotate, flip_h, flip_v):
    """The point of the camera's frame behind a point of the oriented picture."""
    if flip_h:
        x = 1 - x
    if flip_v:
        y = 1 - y
    turns = (rotate // 90) % 4
    return ((x, y), (y, 1 - x), (1 - x, 1 - y), (1 - y, x))[turns]


def reorient_pan(old, new):
    """``new`` with its pan moved to follow a change of rotation or flips.

    The pan is a point of the oriented picture, so turning the picture
    without moving the pan would show a different part of the scene.
    """
    keys = ("rotate", "flip_h", "flip_v")
    if all(old[k] == new[k] for k in keys):
        return new
    u, v = to_camera(old["pan_x"], old["pan_y"], *(old[k] for k in keys))
    view = dict(new)
    view["pan_x"], view["pan_y"] = to_oriented(u, v, *(new[k] for k in keys))
    return view


def _number(value, name):
    """``value`` as a finite float, or ValueError naming the field."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def parse_region(value):
    """A region as (x1, y1, x2, y2) fractions of the picture, or ValueError.

    Takes four numbers, in a list or a comma-separated string. Corners
    outside the picture are pulled to its edge.
    """
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",")]
        try:
            value = [float(part) for part in parts]
        except ValueError as err:
            raise ValueError("region must be four numbers: x1,y1,x2,y2") from err
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("region must be four numbers: x1,y1,x2,y2")
    x1, y1, x2, y2 = (max(0.0, min(1.0, _number(n, "region"))) for n in value)
    if x2 <= x1 or y2 <= y1:
        raise ValueError("region is empty: it needs x1 < x2 and y1 < y2, "
                         "as fractions of the picture from 0 to 1")
    return x1, y1, x2, y2


# The closest a still may zoom about a point. Past the stream's ZOOM_MAX: a
# still is cut from the frame and never scaled back up, so a closer cut costs
# nothing but its own pixels.
STILL_ZOOM_MAX = 32.0


def centered_region(x, y, zoom):
    """The region ``zoom`` times closer about (x, y), kept inside the picture.

    The same box the stream would show at that zoom and pan, for a still
    that asks for it without moving the stream. ValueError for a point or a
    zoom that is not a number, or a zoom outside 1..STILL_ZOOM_MAX.
    """
    zoom = _number(zoom, "zoom")
    if not ZOOM_MIN <= zoom <= STILL_ZOOM_MAX:
        raise ValueError(f"zoom must be from {ZOOM_MIN:g} to {STILL_ZOOM_MAX:g}")
    return view_region(zoom, _number(x, "center x"), _number(y, "center y"))


def region_box(width, height, region):
    """(x1, y1, x2, y2) in pixels of a region of a width x height picture."""
    x1 = min(width - 1, int(round(region[0] * width)))
    y1 = min(height - 1, int(round(region[1] * height)))
    x2 = max(x1 + 1, min(width, int(round(region[2] * width))))
    y2 = max(y1 + 1, min(height, int(round(region[3] * height))))
    return x1, y1, x2, y2


def plan_view(zoom, view, update):
    """The zoom and view a request asks for: (zoom, view, clamped).

    ``update`` may carry any of VIEW_FIELDS:

    - ``zoom`` sets the zoom, ``zoom_by`` multiplies it
    - ``x`` and ``y`` set the center of the zoomed region, as fractions of
      the picture; ``dx`` and ``dy`` move it, in widths and heights of what
      is on screen (dx 0.5 pans half a screen to the right)
    - ``region`` (x1, y1, x2, y2) zooms and pans to show that box
    - ``rotate``, ``flip_h`` and ``flip_v`` turn and mirror the picture, and
      the pan follows, so the same part of the scene stays in view
    - ``reset`` true goes back to 1x and the middle, before the rest applies

    A zoom outside ZOOM_MIN..ZOOM_MAX, or a center that would put the region
    outside the picture, is pulled in, and ``clamped`` names each field that
    was. Anything else that cannot be applied raises ValueError naming the
    field, and nothing changes.

    The returned view holds the pan as it is shown, so the saved state is
    what a viewer sees.
    """
    if not isinstance(update, dict):
        raise ValueError("the view must be a JSON object")
    unknown = sorted(set(update) - set(VIEW_FIELDS))
    if unknown:
        raise ValueError("unknown field(s): " + ", ".join(unknown)
                         + "; use " + ", ".join(VIEW_FIELDS))
    for a, b in (("zoom", "zoom_by"), ("x", "dx"), ("y", "dy")):
        if a in update and b in update:
            raise ValueError(f"give {a} or {b}, not both")
    if "region" in update:
        taken = [k for k in ("zoom", "zoom_by", "x", "y", "dx", "dy") if k in update]
        if taken:
            raise ValueError("region sets the zoom and the center; leave out "
                             + ", ".join(taken))

    new = dict(VIEW_DEFAULTS)
    new.update(view or {})
    clamped = []
    reset = update.get("reset", False)
    if not isinstance(reset, bool):
        raise ValueError("reset must be true or false")
    if reset:
        zoom, new["pan_x"], new["pan_y"] = ZOOM_MIN, 0.5, 0.5
    # Start from what is on screen. The saved pan can be one the current
    # zoom cannot reach (the viewer page keeps it for the next zoom in), and
    # a request that followed it would move from a place nobody was shown.
    new["pan_x"], new["pan_y"] = clamp_pan(zoom, new["pan_x"], new["pan_y"])

    turned = dict(new)
    if "rotate" in update:
        if isinstance(update["rotate"], bool) or update["rotate"] not in ROTATIONS:
            raise ValueError("rotate must be 0, 90, 180 or 270")
        turned["rotate"] = int(update["rotate"])
    for key in ("flip_h", "flip_v"):
        if key in update:
            if not isinstance(update[key], bool):
                raise ValueError(f"{key} must be true or false")
            turned[key] = update[key]
    new = reorient_pan(new, turned)

    wanted_zoom = zoom
    wanted_x = wanted_y = None
    if "region" in update:
        x1, y1, x2, y2 = parse_region(update["region"])
        wanted_zoom = 1.0 / max(x2 - x1, y2 - y1)
        wanted_x, wanted_y = (x1 + x2) / 2, (y1 + y2) / 2
    elif "zoom" in update:
        wanted_zoom = _number(update["zoom"], "zoom")
    elif "zoom_by" in update:
        factor = _number(update["zoom_by"], "zoom_by")
        if factor <= 0:
            raise ValueError("zoom_by must be greater than 0")
        wanted_zoom = zoom * factor
    zoom = max(ZOOM_MIN, min(ZOOM_MAX, wanted_zoom))
    if abs(zoom - wanted_zoom) > 1e-9:
        clamped.append("zoom")

    # A relative move starts from the center as the new zoom shows it.
    shown_x, shown_y = clamp_pan(zoom, new["pan_x"], new["pan_y"])
    span = 1.0 / zoom
    if "x" in update:
        wanted_x = _number(update["x"], "x")
    elif "dx" in update:
        wanted_x = shown_x + _number(update["dx"], "dx") * span
    if "y" in update:
        wanted_y = _number(update["y"], "y")
    elif "dy" in update:
        wanted_y = shown_y + _number(update["dy"], "dy") * span
    pan_x, pan_y = clamp_pan(zoom,
                             shown_x if wanted_x is None else wanted_x,
                             shown_y if wanted_y is None else wanted_y)
    if wanted_x is not None and abs(pan_x - wanted_x) > 1e-9:
        clamped.append("x")
    if wanted_y is not None and abs(pan_y - wanted_y) > 1e-9:
        clamped.append("y")
    new["pan_x"], new["pan_y"] = pan_x, pan_y
    return zoom, new, clamped


def describe_view(zoom, view):
    """The view as the API reports it, under the names plan_view takes.

    ``x`` and ``y`` are the center as shown, and ``region`` the part of the
    picture on screen, all as fractions of the picture.
    """
    x, y = clamp_pan(zoom, view["pan_x"], view["pan_y"])
    x1, y1, x2, y2 = view_region(zoom, x, y)
    return {
        "zoom": round(zoom, 4),
        "x": round(x, 4),
        "y": round(y, 4),
        "rotate": view["rotate"],
        "flip_h": view["flip_h"],
        "flip_v": view["flip_v"],
        "region": describe_region((x1, y1, x2, y2)),
    }


def describe_region(region):
    return {key: round(value, 4)
            for key, value in zip(("x1", "y1", "x2", "y2"), region, strict=True)}


# ---------- stills ----------

_GRID_STEPS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25)
# The finest grid that still leaves this many pixels between lines, and no
# more than this many spaces across the longer side. A finer one hides a
# small still behind its own lines and labels.
_GRID_MIN_GAP = 40
_GRID_MAX_SPACES = 10


def _grid_step(region, width, height):
    x1, y1, x2, y2 = region
    for step in _GRID_STEPS:
        gap = min(step / (x2 - x1) * width, step / (y2 - y1) * height)
        spaces = max(x2 - x1, y2 - y1) / step
        if gap >= _GRID_MIN_GAP and spaces <= _GRID_MAX_SPACES + 1e-9:
            return step
    return _GRID_STEPS[-1]


def _grid_label(value):
    return f"{value:.4f}".rstrip("0").rstrip(".") or "0"


def grid_lines(region, width, height):
    """The lines of a coordinate grid over a still of ``region``.

    Returns [{"axis": "x" or "y", "pos": pixel, "label": text}]. Each line
    sits at a round fraction of the whole picture and is labeled with it,
    so a position read off a zoomed or cropped still is one the view and
    region options take as it is.
    """
    x1, y1, x2, y2 = region
    step = _grid_step(region, width, height)
    lines = []
    for axis, low, high, size in (("x", x1, x2, width), ("y", y1, y2, height)):
        index = math.floor(low / step + 1e-9) + 1
        while index * step < high - 1e-9:
            value = index * step
            lines.append({"axis": axis,
                          "pos": int(round((value - low) / (high - low) * size)),
                          "label": _grid_label(value)})
            index += 1
    return lines


def fit_size(width, height, max_size):
    """(width, height) scaled down so the longer side is at most ``max_size``."""
    longest = max(width, height)
    if not max_size or longest <= max_size:
        return width, height
    scale = max_size / longest
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def still_options(region=None, max_size=None, grid=False, fresh=False,
                  full_res=False, raw=False):
    """The query a still's options make for the streamer's /snapshot, checked.

    Returns {} for a plain snapshot. Raises ValueError for a region or size
    that cannot be used, so a caller hears it before any request is made.
    """
    query = {}
    if region is not None:
        query["region"] = ",".join(f"{n:.6g}" for n in parse_region(region))
    if max_size is not None:
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < MAX_SIZE_MIN:
            raise ValueError(f"max_size must be a whole number of pixels, {MAX_SIZE_MIN} or more")
        query["max"] = str(max_size)
    for key, on in (("grid", grid), ("fresh", fresh), ("full_res", full_res), ("raw", raw)):
        if on:
            query[key] = "1"
    if raw and (region is not None or grid):
        raise ValueError("raw is the camera's frame as delivered; it takes no region or grid")
    return query


def orient(frame, rotate, flip_h, flip_v, cv2=None):
    """The frame turned ``rotate`` degrees clockwise, then mirrored.

    Mirrored after the turn, so "horizontal" is left-right as the viewer sees
    it. A quarter turn swaps width and height. Pass ``cv2`` where it is
    loaded: on a 1080p frame its rotate and flip are 7 and 40 times faster
    than numpy's copies, which would otherwise cost more than the JPEG
    encode. Without it (the tests), numpy gives the same pixels.
    """
    turns = (rotate // 90) % 4
    if cv2 is not None:
        if turns:
            codes = {1: cv2.ROTATE_90_CLOCKWISE, 2: cv2.ROTATE_180, 3: cv2.ROTATE_90_COUNTERCLOCKWISE}
            frame = cv2.rotate(frame, codes[turns])
        if flip_h and flip_v:
            frame = cv2.flip(frame, -1)
        elif flip_h:
            frame = cv2.flip(frame, 1)
        elif flip_v:
            frame = cv2.flip(frame, 0)
        return frame

    import numpy as np

    if turns:
        # np.rot90 turns anticlockwise; -turns is clockwise.
        frame = np.rot90(frame, -turns)
    if flip_h:
        frame = frame[:, ::-1]
    if flip_v:
        frame = frame[::-1, :]
    return np.ascontiguousarray(frame)
