# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
lager.automation.webcam.controls

Camera modes, camera controls, the picture transforms the webcam streamer
applies, the stills it cuts from a frame and the recordings it makes, as
plain functions.

The streamer (the script ``service.py`` generates for each stream) loads this
file by path rather than importing the ``lager`` package, so it must stay
standalone: the standard library and numpy only, never ``lager`` or cv2.
A function that needs cv2 takes it as an argument. That also keeps the
module testable without a camera.

Cameras differ a great deal -- some have no exposure control, some call it
by another name -- so everything here reports what the camera has, and the
viewer page shows only that.
"""

import math
import numbers
import os
import re
import subprocess
import time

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
# Two positions closer than this are the same. Just over half the 0.0001
# that describe_view rounds to, so a reported view sent back is never said
# to be clamped.
_SAME = 6e-5


# --list-ctrls-menus is --list-ctrls plus the items under each menu control.
LIST_CONTROLS = "--list-ctrls-menus"


# Cameras v4l2-ctl cannot reach are served by a backend registered here for
# the start of their device name: a Mac's "avfoundation:" cameras, through
# CoreMediaIO and AVFoundation (lager.host.darwin_camera). A backend has
# list_modes(device), read_controls(device) -- in parse_controls' form, under
# the V4L2 names CONTROL_NAMES uses -- write_control(device, name, value)
# and name(device). Nothing is registered on a Linux Box.
BACKENDS = {}


def _backend(device):
    for prefix, backend in BACKENDS.items():
        if str(device).startswith(prefix):
            return backend
    return None


def camera_name(device):
    """The camera's name from its backend, or None (Linux reads sysfs instead)."""
    backend = _backend(device)
    return backend.name(device) if backend else None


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
    backend = _backend(device)
    if backend:
        return backend.list_modes(device)
    return parse_modes(_v4l2(device, "--list-formats-ext", run=run))


def largest_mode(modes, like=None):
    """The biggest size in ``list_modes`` output at its slowest frame rate, or None.

    The slowest rate, because this is for one still: it needs the least USB
    bandwidth, and a camera exposes longer at it in poor light.

    With ``like``, a mode, only sizes of its aspect ratio count. A camera
    shows another part of the scene at another ratio, so a position on one
    picture would be a different place on the other.
    """
    if like is not None:
        shape = like["width"] / like["height"]
        modes = [m for m in modes if abs(m["width"] / m["height"] - shape) < 0.01 * shape]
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
    backend = _backend(device)
    if backend:
        return backend.read_controls(device)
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
    backend = _backend(device)
    if backend:
        return backend.write_control(device, name, value)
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
                pan = float(update[key])
            except (TypeError, ValueError):
                continue
            if not math.isnan(pan):     # NaN would pass the clamp as 1.0
                view[key] = max(0.0, min(1.0, pan))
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
    """``value`` as a finite float, or ValueError naming the field.

    Any real number, numpy's among them, but not a bool.
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a number")
    try:
        number = float(value)
    except OverflowError:       # an int too large for a float
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def parse_region(value):
    """A region as (x1, y1, x2, y2) fractions of the picture, or ValueError.

    Takes four numbers, in any sequence or a comma-separated string. Corners
    outside the picture are pulled to its edge.
    """
    shape = "region must be four numbers: x1,y1,x2,y2"
    if isinstance(value, str):
        try:
            value = [float(part) for part in value.split(",")]
        except ValueError as err:
            raise ValueError(shape) from err
    try:
        corners = list(value)
    except TypeError as err:
        raise ValueError(shape) from err
    if len(corners) != 4:
        raise ValueError(shape)
    x1, y1, x2, y2 = (max(0.0, min(1.0, _number(n, "region"))) for n in corners)
    if x2 <= x1 or y2 <= y1:
        raise ValueError("region is empty: it needs x1 < x2 and y1 < y2, "
                         "as fractions of the picture from 0 to 1")
    return x1, y1, x2, y2


# The closest a still may zoom about a point. More than the stream's
# ZOOM_MAX, because a still is cut from the frame and never scaled back up.
STILL_ZOOM_MAX = 32.0


def centered_region(x, y, zoom):
    """The region ``zoom`` times closer about (x, y), kept inside the picture.

    ValueError for a point or a zoom that is not a number, or a zoom outside
    1..STILL_ZOOM_MAX.
    """
    zoom = _number(zoom, "zoom")
    if not ZOOM_MIN <= zoom <= STILL_ZOOM_MAX:
        raise ValueError(f"zoom must be from {ZOOM_MIN:g} to {STILL_ZOOM_MAX:g}")
    return view_region(zoom, _number(x, "center x"), _number(y, "center y"))


def still_region(region=None, center=None, zoom=None):
    """The region a still asks for, or None when it asks for none.

    Either ``region`` itself, or the part ``zoom`` times closer about
    ``center``, an (x, y). ValueError for both at once, or for a center
    without a zoom or a zoom without a center.
    """
    if center is None and zoom is None:
        return region
    if region is not None:
        raise ValueError("give a region, or a center and a zoom, not both")
    try:
        x, y = center
    except (TypeError, ValueError):
        zoom = None
    if zoom is None:
        raise ValueError("a still about a point needs a center (x, y) and a zoom")
    return centered_region(x, y, zoom)


def region_box(width, height, region):
    """(x1, y1, x2, y2) in pixels of a region of a width x height picture."""
    x1 = min(width - 1, int(round(region[0] * width)))
    y1 = min(height - 1, int(round(region[1] * height)))
    x2 = max(x1 + 1, min(width, int(round(region[2] * width))))
    y2 = max(y1 + 1, min(height, int(round(region[3] * height))))
    return x1, y1, x2, y2


def _check_view_request(update):
    """ValueError unless ``update`` is a dict of VIEW_FIELDS that gives
    nothing two ways."""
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
    if not isinstance(update.get("reset", False), bool):
        raise ValueError("reset must be true or false")


def _reoriented(view, update):
    """``view`` turned and mirrored as the request asks, its pan following."""
    turned = dict(view)
    if "rotate" in update:
        if isinstance(update["rotate"], bool) or update["rotate"] not in ROTATIONS:
            raise ValueError("rotate must be 0, 90, 180 or 270")
        turned["rotate"] = int(update["rotate"])
    for key in ("flip_h", "flip_v"):
        if key in update:
            if not isinstance(update[key], bool):
                raise ValueError(f"{key} must be true or false")
            turned[key] = update[key]
    return reorient_pan(view, turned)


def _requested_zoom(zoom, update, region):
    """The zoom the request asks for, before the limits are applied."""
    if region is not None:
        return 1.0 / max(region[2] - region[0], region[3] - region[1])
    if "zoom" in update:
        return _number(update["zoom"], "zoom")
    if "zoom_by" in update:
        factor = _number(update["zoom_by"], "zoom_by")
        if factor <= 0:
            raise ValueError("zoom_by must be greater than 0")
        return zoom * factor
    return zoom


def _requested_center(update, region, shown, span):
    """(x, y) the request asks for, with None for an axis it leaves alone.

    ``shown`` is the center on screen and ``span`` the fraction of the
    picture on screen, which is what a relative move is measured in.
    """
    if region is not None:
        return (region[0] + region[2]) / 2, (region[1] + region[3]) / 2
    wanted = []
    for at, move, base in (("x", "dx", shown[0]), ("y", "dy", shown[1])):
        if at in update:
            wanted.append(_number(update[at], at))
        elif move in update:
            wanted.append(base + _number(update[move], move) * span)
        else:
            wanted.append(None)
    return tuple(wanted)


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

    The request starts from the pan on screen, and the returned view holds
    the pan as shown. The saved pan can be one the zoom cannot reach, which
    the viewer page keeps for its next zoom in; a request that started there
    would move from a place nobody was shown.
    """
    _check_view_request(update)
    new = dict(VIEW_DEFAULTS)
    new.update(view or {})
    if update.get("reset"):
        zoom, new["pan_x"], new["pan_y"] = ZOOM_MIN, 0.5, 0.5
    new["pan_x"], new["pan_y"] = clamp_pan(zoom, new["pan_x"], new["pan_y"])
    new = _reoriented(new, update)

    region = parse_region(update["region"]) if "region" in update else None
    wanted_zoom = _requested_zoom(zoom, update, region)
    zoom = max(ZOOM_MIN, min(ZOOM_MAX, wanted_zoom))
    shown = clamp_pan(zoom, new["pan_x"], new["pan_y"])
    wanted = _requested_center(update, region, shown, 1.0 / zoom)
    center = clamp_pan(zoom, *(at if asked is None else asked
                               for at, asked in zip(shown, wanted, strict=True)))
    new["pan_x"], new["pan_y"] = center

    clamped = ["zoom"] if abs(zoom - wanted_zoom) > _SAME else []
    clamped += [name for name, at, asked in zip(("x", "y"), center, wanted, strict=True)
                if asked is not None and abs(at - asked) > _SAME]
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

# A still's long edge, in pixels, is never scaled below this.
MAX_SIZE_MIN = 16
# JPEG quality of a still. The stream's own frames use 80.
STILL_QUALITY = 95
# A still's yes-or-no options, as /snapshot takes them in its query.
STILL_FLAGS = ("raw", "grid", "fresh", "full_res")

_GRID_STEPS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25)
# A grid is the finest that leaves this many pixels between lines and no
# more than this many spaces across the longer side. Finer, and a small
# still is hidden by its own lines and labels.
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


def _pixels(max_size):
    """``max_size`` as an int, or None when there is none. ValueError if it
    is not a whole number of pixels, MAX_SIZE_MIN or more."""
    if max_size is None:
        return None
    if (isinstance(max_size, bool) or not isinstance(max_size, numbers.Integral)
            or max_size < MAX_SIZE_MIN):
        raise ValueError(f"max_size must be a whole number of pixels, {MAX_SIZE_MIN} or more")
    return int(max_size)


def check_still(region=None, max_size=None, grid=False, raw=False):
    """A still's (region, max_size), checked, or ValueError saying what is wrong.

    The one check for every way to ask for a still: the Python API, the
    box's command endpoint and the streamer's own /snapshot.
    """
    if region is not None:
        region = parse_region(region)
    max_size = _pixels(max_size)
    if raw and (region is not None or grid):
        raise ValueError("raw is the camera's frame as delivered; it takes no region or grid")
    return region, max_size


def still_query(region=None, max_size=None, grid=False, fresh=False,
                full_res=False, raw=False):
    """A still's options as the fields of a /snapshot query: {} for none.

    ValueError for a region or size that cannot be used, so a caller hears
    it before any request is made.
    """
    region, max_size = check_still(region, max_size, grid, raw)
    query = {}
    if region is not None:
        # repr: the shortest text that reads back as the same number, so
        # the streamer checks the region this function checked.
        query["region"] = ",".join(repr(n) for n in region)
    if max_size is not None:
        query["max_size"] = str(max_size)
    flags = dict(raw=raw, grid=grid, fresh=fresh, full_res=full_res)
    query.update({name: "1" for name in STILL_FLAGS if flags[name]})
    return query


def needs_still_support(query):
    """Whether a still_query needs a streamer that has these options.

    An older streamer knows only ``raw``. It ignores the rest, and answers
    with the stream's own picture and no description.
    """
    return bool(set(query) - {"raw"})


def parse_still_query(query):
    """The reverse of still_query, from what ``urllib.parse.parse_qs`` gives.

    Returns a dict of ``region``, ``max_size`` and each of STILL_FLAGS.
    ValueError for an option that cannot be used.
    """
    def first(name):
        return query[name][0] if name in query else None

    options = {name: first(name) in ("1", "true") for name in STILL_FLAGS}
    max_size = first("max_size")
    if max_size is not None:
        try:
            max_size = int(max_size)
        except ValueError:
            max_size = 0        # check_still refuses it, with the message
    options["region"], options["max_size"] = check_still(
        first("region"), max_size, options["grid"], options["raw"])
    return options


def describe_still(width, height, region, source_size, scale, grid=False, raw=False):
    """What a still shows, as /snapshot reports it in X-Lager-Frame.

    ``region`` is the part of the picture in it, ``source_size`` the
    (width, height) of the whole picture it was cut from, and ``scale`` its
    pixels per camera pixel: above 1 when the stream's zoom scaled it up.
    """
    return {"width": width, "height": height, "region": describe_region(region),
            "source": {"width": source_size[0], "height": source_size[1]},
            "scale": round(scale, 4), "grid": bool(grid), "raw": bool(raw)}


def draw_grid(image, region, cv2):
    """Draw grid_lines on a still of ``region``, labeled along its top and left."""
    height, width = image.shape[:2]
    scale = max(0.4, max(width, height) / 1600.0)
    thick = max(1, int(round(scale * 2)))
    # Magenta: rare on a bench of green boards, black parts and wood.
    color, edge = (255, 0, 255), (0, 0, 0)
    pad = int(round(6 * scale)) + 2
    for line in grid_lines(region, width, height):
        pos = line["pos"]
        if line["axis"] == "x":
            start, end = (pos, 0), (pos, height - 1)
            at = (pos + pad, int(round(22 * scale)) + pad)
        else:
            start, end = (0, pos), (width - 1, pos)
            at = (pad, pos - pad)
        cv2.line(image, start, end, color, thick)
        # Outlined, so a label reads on a light or a dark background.
        cv2.putText(image, line["label"], at, cv2.FONT_HERSHEY_SIMPLEX, scale, edge,
                    thick + 2, cv2.LINE_AA)
        cv2.putText(image, line["label"], at, cv2.FONT_HERSHEY_SIMPLEX, scale, color,
                    thick, cv2.LINE_AA)
    return image


def render_still(frame, cv2, view=None, region=None, max_size=None, grid=False):
    """(jpeg bytes, description) of a still cut from one camera frame.

    ``view`` gives the rotation and flips to apply first; None keeps the
    frame as the camera delivered it. ``region`` is the part of the picture
    to keep, all of it when None. The cut keeps the camera's own pixels: it
    is never scaled up, as the stream's zoom is, only down to ``max_size``
    on its longer side. (None, None) if the JPEG cannot be made.
    """
    if view is not None and (view["rotate"] or view["flip_h"] or view["flip_v"]):
        frame = orient(frame, view["rotate"], view["flip_h"], view["flip_v"], cv2=cv2)
    height, width = frame.shape[:2]
    region = region or (0.0, 0.0, 1.0, 1.0)
    x1, y1, x2, y2 = region_box(width, height, region)
    still = frame if (x1, y1, x2, y2) == (0, 0, width, height) else frame[y1:y2, x1:x2]
    out_w, out_h = fit_size(x2 - x1, y2 - y1, max_size)
    if (out_w, out_h) != (x2 - x1, y2 - y1):
        still = cv2.resize(still, (out_w, out_h), interpolation=cv2.INTER_AREA)
    if grid:
        # On a copy: ``still`` can be the frame the stream is also sending.
        still = draw_grid(still.copy(), region, cv2)
    ok, encoded = cv2.imencode(".jpg", still, [cv2.IMWRITE_JPEG_QUALITY, STILL_QUALITY])
    if not ok:
        return None, None
    return encoded.tobytes(), describe_still(
        out_w, out_h, region, (width, height), out_w / (x2 - x1), grid=grid, raw=view is None)


# ---------- recordings ----------

# A recording's length in seconds. The video comes back whole in one answer,
# as a snapshot does, so it cannot be long.
RECORD_MIN_S = 0.5
RECORD_MAX_S = 60.0
RECORD_FPS_MIN = 1.0
RECORD_FPS_MAX = 60.0
# The frame rate when none is asked for: the stream's own, up to this.
RECORD_FPS_DEFAULT_MAX = 30.0
# MPEG-4 Part 2: the one codec for .mp4 that every OpenCV build writes. The
# pip wheels have no H.264 encoder.
RECORD_CODEC = "mp4v"
# A recording stops when its file reaches this size, because the video
# travels whole in one answer. OpenCV 4.10 gives no control of the bit rate:
# no encoder option in OPENCV_FFMPEG_WRITER_OPTIONS and no
# VIDEOWRITER_PROP_QUALITY changed the file. On a bench where little moved it
# was 3 Mbit/s at 640x480, 11 Mbit/s at 1280x960 and 90 Mbit/s at 3264x2448.
RECORD_MAX_BYTES = 64 * 1024 * 1024
# The longer side of a recording, in pixels, when none is asked for. A minute
# of that bench at this size is 27 MB, which leaves room under
# RECORD_MAX_BYTES for a scene that moves. At 1280 it is over 80 MB.
RECORD_SIZE_DEFAULT = 640
# How much longer than the recording a caller of /record waits for the
# answer: 5 s for the first frame, one frame time, and the video read back.
RECORD_WAIT_S = 15.0


def check_recording(duration, fps=None, max_size=None):
    """A recording's (duration, fps, max_size), checked, or ValueError.

    The one check for every way to ask for a recording, as check_still is
    for stills. ``fps`` and ``max_size`` stay None when not given.
    """
    duration = _number(duration, "duration")
    if not RECORD_MIN_S <= duration <= RECORD_MAX_S:
        raise ValueError(f"duration must be from {RECORD_MIN_S:g} to {RECORD_MAX_S:g} seconds")
    if fps is not None:
        fps = _number(fps, "fps")
        if not RECORD_FPS_MIN <= fps <= RECORD_FPS_MAX:
            raise ValueError(f"fps must be from {RECORD_FPS_MIN:g} to {RECORD_FPS_MAX:g}")
    return duration, fps, _pixels(max_size)


def record_query(duration, fps=None, max_size=None):
    """A recording's options as the fields of a /record query, checked."""
    duration, fps, max_size = check_recording(duration, fps, max_size)
    query = {"duration": repr(duration)}
    if fps is not None:
        query["fps"] = repr(fps)
    if max_size is not None:
        query["max_size"] = str(max_size)
    return query


def parse_record_query(query):
    """The reverse of record_query, from what ``urllib.parse.parse_qs`` gives.

    Returns a dict of ``duration``, ``fps`` and ``max_size``. ValueError for
    an option that is missing or cannot be used.
    """
    def number(name, convert):
        text = query[name][0] if name in query else None
        try:
            return None if text is None else convert(text)
        except ValueError:
            return text         # check_recording refuses it, with the message

    duration = number("duration", float)
    if duration is None:
        raise ValueError("duration is required, in seconds")
    return dict(zip(("duration", "fps", "max_size"), check_recording(
        duration, number("fps", float), number("max_size", int)), strict=True))


def default_record_fps(mode_fps):
    """The frame rate of a recording that asks for none: the stream mode's
    own, kept within RECORD_FPS_MIN and RECORD_FPS_DEFAULT_MAX."""
    try:
        rate = _number(mode_fps, "fps")
    except ValueError:
        return RECORD_FPS_DEFAULT_MAX
    return max(RECORD_FPS_MIN, min(RECORD_FPS_DEFAULT_MAX, rate))


def video_size(width, height, max_size):
    """The (width, height) of a recording of a width x height picture: no
    longer than ``max_size`` on its longer side, and even, as encoders want."""
    width, height = fit_size(width, height, max_size)
    return max(2, width - width % 2), max(2, height - height % 2)


def fit_frame(frame, size, cv2):
    """``frame`` at exactly ``size`` (width, height).

    Scaled to fit, with black bars where its shape differs: a recording has
    one frame size, and the picture changes size when it is turned or the
    mode changes.
    """
    width, height = size
    frame_height, frame_width = frame.shape[:2]
    if (frame_width, frame_height) == (width, height):
        return frame
    scale = min(width / frame_width, height / frame_height)
    scaled_size = (max(1, min(width, int(round(frame_width * scale)))),
                   max(1, min(height, int(round(frame_height * scale)))))
    scaled = cv2.resize(frame, scaled_size, interpolation=cv2.INTER_AREA)
    if scaled_size == (width, height):
        return scaled

    import numpy as np

    canvas = np.zeros((height, width, 3), dtype=scaled.dtype)
    left, top = (width - scaled_size[0]) // 2, (height - scaled_size[1]) // 2
    canvas[top:top + scaled_size[1], left:left + scaled_size[0]] = scaled
    return canvas


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def record_video(path, newest_frame, cv2, duration, fps, size, max_bytes=RECORD_MAX_BYTES,
                 now=time.monotonic, sleep=time.sleep, file_size=_file_size):
    """Write ``duration`` seconds of video to ``path``, and describe it.

    One frame goes in every 1/fps seconds: whatever ``newest_frame()`` gives
    at that moment. A camera slower than ``fps`` has its frames repeated and
    a stream that pauses shows as a still picture, so the video keeps the
    time of the scene. The video holds a whole number of frames, so it can
    be up to one frame time longer than ``duration``. The recording takes as
    long as the video plays, and never longer.

    The description has ``width``, ``height``, ``fps``, ``codec`` and:

    - ``frames`` and ``duration_s``: what the video holds.
    - ``truncated``: None, or why the video is shorter than was asked for.
      "size": the file reached ``max_bytes`` and the recording stopped
      there. "slow": the encoder did not keep up, so the time ran out with
      frames still to write; the video then plays fast.
    - ``camera_frames``: how many different frames ``newest_frame`` gave.
      Fewer than ``frames`` when the camera is slower than ``fps``.
    - ``stalled_s``: the longest time with no new frame from the camera.

    RuntimeError if OpenCV cannot open the video file.
    """
    def wait_until(moment):
        remaining = moment - now()
        if remaining > 0:
            sleep(remaining)

    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*RECORD_CODEC), fps, size)
    written, camera_frames, stalled, truncated = 0, 0, 0.0, None
    newest = fitted = None
    try:
        if not writer.isOpened():
            raise RuntimeError("OpenCV could not open an MPEG-4 video file to write.")
        # 1e-6: 0.1 s at 30 fps is 3 frames, though 0.1 * 30 is a little over 3.
        wanted = max(1, math.ceil(duration * fps - 1e-6))
        start = changed = now()
        while written < wanted:
            if file_size(path) >= max_bytes:
                truncated = "size"
                break
            if now() >= start + wanted / fps:
                truncated = "slow"
                break
            wait_until(start + written / fps)
            frame, moment = newest_frame(), now()
            if frame is not newest:
                newest, fitted = frame, fit_frame(frame, size, cv2)
                camera_frames, changed = camera_frames + 1, moment
            stalled = max(stalled, moment - changed)
            writer.write(fitted)
            written += 1
        # The last frame is on screen for a frame time, as the others are.
        wait_until(start + written / fps)
    finally:
        writer.release()
    return {"width": size[0], "height": size[1], "fps": fps, "frames": written,
            "camera_frames": camera_frames, "stalled_s": round(stalled, 3),
            "duration_s": round(written / fps, 3), "truncated": truncated,
            "codec": RECORD_CODEC}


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
