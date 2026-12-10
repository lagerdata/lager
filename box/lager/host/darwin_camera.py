# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""A Mac camera's modes, name and image controls, for webcam nets.

On a Linux Box these come from ``v4l2-ctl``. A Mac has no V4L2, so here the
modes and the name come from AVFoundation, and the controls from CoreMediaIO,
which gives any process a UVC camera's controls without root. They are
reported in the form ``lager.automation.webcam.controls`` parses from
``v4l2-ctl``, under the same V4L2 names, so everything built on that module
(the viewer page, ``set_control``, ``lock_controls``, saved settings, full
resolution stills) works on a Mac unchanged.

``Backend`` is registered in ``controls.BACKENDS`` for "avfoundation:" devices
by the host agent (``darwin_webcam.install``) and by a Mac's stream. Only the
standard library, ctypes and pyobjc are used, since the stream loads this
file by path, outside the lager package.

Not reachable this way on a BRIO, so left out: white balance. CoreMediaIO's
white balance control there has no range, ignores a value written to it,
and its auto flag does not follow the camera's.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import logging
import struct
import subprocess
import sys
import time

logger = logging.getLogger(__name__)

# V4L2 name -> CoreMediaIO feature control class, for the controls that are
# a value. CONTROL_NAMES in controls.py says which logical control each is.
VALUE_CLASSES = {
    "brightness": "brit",
    "contrast": "ctst",
    "saturation": "satu",
    "hue": "hue ",
    "gamma": "gmma",
    "sharpness": "shrp",
    "gain": "gain",
    "backlight_compensation": "bklt",
    "exposure_time_absolute": "xpsr",
    "focus_absolute": "fcus",
}
# V4L2 name of an auto switch -> the control class whose automatic/manual
# property it is.
SWITCH_CLASSES = {
    "auto_exposure": "xpsr",
    "focus_automatic_continuous": "fcus",
}
POWER_LINE = "power_line_frequency"
POWER_LINE_CLASS = "pwfq"
POWER_LINE_MENU = {0: "Disabled", 1: "50 Hz", 2: "60 Hz"}
# UVC's values for auto_exposure, as controls.EXPOSURE_MANUAL/EXPOSURE_AUTO.
EXPOSURE_MANUAL, EXPOSURE_AUTO = 1, 3
EXPOSURE_MENU = {EXPOSURE_MANUAL: "Manual Mode", EXPOSURE_AUTO: "Aperture Priority Mode"}
# The value each control governed by a switch takes over from.
GOVERNED = {"exposure_time_absolute": "auto_exposure",
            "focus_absolute": "focus_automatic_continuous"}
# Controls whose own automatic/manual mode CoreMediaIO ties to a switch: a
# BRIO's gain is automatic while its exposure is. UVC has no gain switch, so
# a Linux Box shows gain as a plain value; here it follows auto_exposure.
FOLLOWS = {"gain": "auto_exposure"}


def _fourcc(text):
    return struct.unpack(">I", text.encode("latin1"))[0]


class _Address(ctypes.Structure):
    _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32),
                ("element", ctypes.c_uint32)]


class _Range(ctypes.Structure):
    _fields_ = [("min", ctypes.c_double), ("max", ctypes.c_double)]


_SYSTEM_OBJECT = 1
_GLOBAL = _fourcc("glob")


class Cmio:
    """The few CoreMediaIO calls a camera's controls need, through ctypes.

    Every lookup starts from the system object, so a camera that was
    unplugged and plugged back in (it gets new object IDs) is found again.
    """

    def __init__(self):
        lib = ctypes.CDLL("/System/Library/Frameworks/CoreMediaIO.framework/CoreMediaIO")
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long,
                                          ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        address = ctypes.POINTER(_Address)
        lib.CMIOObjectHasProperty.argtypes = [ctypes.c_uint32, address]
        lib.CMIOObjectHasProperty.restype = ctypes.c_bool
        lib.CMIOObjectGetPropertyDataSize.argtypes = [
            ctypes.c_uint32, address, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32)]
        lib.CMIOObjectGetPropertyData.argtypes = [
            ctypes.c_uint32, address, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        lib.CMIOObjectSetPropertyData.argtypes = [
            ctypes.c_uint32, address, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_void_p]
        self._lib, self._cf = lib, cf
        # kCMIOHardwarePropertyRunLoop = NULL: CoreMediaIO runs its own
        # thread for notifications. Without it a process with no main run
        # loop, such as the host agent, keeps the list of cameras it first
        # saw, and never finds one that was plugged back in.
        none = ctypes.c_void_p(None)
        self._set(_SYSTEM_OBJECT, "rnlp", none)

    def _address(self, selector):
        return _Address(_fourcc(selector), _GLOBAL, 0)

    def _get(self, obj, selector, value):
        address, used = self._address(selector), ctypes.c_uint32()
        if not self._lib.CMIOObjectHasProperty(obj, ctypes.byref(address)):
            return None
        err = self._lib.CMIOObjectGetPropertyData(obj, ctypes.byref(address), 0, None,
                                                  ctypes.sizeof(value), ctypes.byref(used),
                                                  ctypes.byref(value))
        return value if err == 0 else None

    def _set(self, obj, selector, value):
        address = self._address(selector)
        return self._lib.CMIOObjectSetPropertyData(obj, ctypes.byref(address), 0, None,
                                                   ctypes.sizeof(value), ctypes.byref(value)) == 0

    def _ids(self, obj, selector):
        address, size = self._address(selector), ctypes.c_uint32()
        if self._lib.CMIOObjectGetPropertyDataSize(obj, ctypes.byref(address), 0, None,
                                                   ctypes.byref(size)):
            return []
        found = (ctypes.c_uint32 * (size.value // 4))()
        used = ctypes.c_uint32()
        if self._lib.CMIOObjectGetPropertyData(obj, ctypes.byref(address), 0, None, size,
                                               ctypes.byref(used), found):
            return []
        return list(found)[:used.value // 4]

    def _text(self, obj, selector):
        ref = self._get(obj, selector, ctypes.c_void_p())
        if ref is None or not ref.value:
            return None
        buf = ctypes.create_string_buffer(1024)
        ok = self._cf.CFStringGetCString(ref.value, buf, len(buf), 0x08000100)  # UTF-8
        self._cf.CFRelease(ref.value)
        return buf.value.decode("utf-8", "replace") if ok else None

    def controls(self, unique_id):
        """{class fourcc: object ID} of the camera with this unique ID; {} if absent."""
        for device in self._ids(_SYSTEM_OBJECT, "dev#"):
            if self._text(device, "uid ") == unique_id:
                found = {}
                for obj in self._ids(device, "ownd"):
                    cls = self._get(obj, "clas", ctypes.c_uint32())
                    if cls is not None:
                        found[struct.pack(">I", cls.value).decode("latin1")] = obj
                return found
        return {}

    def value(self, obj):
        value = self._get(obj, "fcnv", ctypes.c_float())
        return None if value is None else value.value

    def value_range(self, obj):
        found = self._get(obj, "fcnr", _Range())
        return None if found is None else (found.min, found.max)

    def automatic(self, obj):
        """True or False for a control with an automatic/manual mode, else None."""
        value = self._get(obj, "fcam", ctypes.c_uint32())
        return None if value is None else bool(value.value)

    def set_value(self, obj, value):
        return self._set(obj, "fcnv", ctypes.c_float(value))

    def set_automatic(self, obj, on):
        return self._set(obj, "fcam", ctypes.c_uint32(1 if on else 0))


def _avf_device(unique_id):
    import AVFoundation

    for media in (AVFoundation.AVMediaTypeVideo, AVFoundation.AVMediaTypeMuxed):
        for device in AVFoundation.AVCaptureDevice.devicesWithMediaType_(media) or ():
            if str(device.uniqueID()) == unique_id:
                return device
    return None


def _avf_modes(unique_id):
    """[{"width", "height", "fps": [...]}] from the device's formats, largest first."""
    import CoreMedia

    device = _avf_device(unique_id)
    if device is None:
        return []
    sizes = {}
    for fmt in device.formats():
        dims = CoreMedia.CMVideoFormatDescriptionGetDimensions(fmt.formatDescription())
        rates = sizes.setdefault((int(dims.width), int(dims.height)), set())
        for span in fmt.videoSupportedFrameRateRanges():
            fps = round(float(span.maxFrameRate()), 2)
            rates.add(int(fps) if fps.is_integer() else fps)
    return modes_from_sizes(sizes)


def modes_from_sizes(sizes):
    """{(width, height): {fps, ...}} as controls.list_modes gives modes."""
    modes = [{"width": w, "height": h, "fps": sorted(rates, reverse=True)}
             for (w, h), rates in sizes.items() if rates]
    return sorted(modes, key=lambda m: (m["width"] * m["height"], m["width"]), reverse=True)


def _avf_name(unique_id):
    device = _avf_device(unique_id)
    return None if device is None else str(device.localizedName())


class Backend:
    """``controls.BACKENDS["avfoundation:"]``: a Mac camera found by its index.

    ``unique_ids`` lists the cameras' unique IDs in OpenCV's index order
    (``darwin_webcam.unique_ids``). ``pinned``, a stream's own camera, is
    used whatever index is asked about: with that camera unplugged its old
    index is another camera, whose name and modes must not be reported as
    the stream's. ``cmio``, ``modes`` and ``name`` are injectable for tests.
    """

    def __init__(self, unique_ids, cmio=None, modes=None, name=None, pinned=None):
        self._unique_ids = unique_ids
        self._pinned = pinned
        self._cmio = cmio
        self._modes = modes or _avf_modes
        self._name = name or _avf_name

    @property
    def cmio(self):
        if self._cmio is None:
            self._cmio = Cmio()
        return self._cmio

    def unique_id(self, device):
        """The unique ID of the camera at ``avfoundation:<index>``, or None.

        With ``pinned``: that camera's ID while it is attached, else None.
        """
        try:
            index = int(str(device).split(":", 1)[1])
            ids = self._unique_ids()
        except Exception:  # noqa: BLE001 - not an index, or the list cannot be read
            return None
        if self._pinned is not None:
            return self._pinned if self._pinned in ids else None
        return ids[index] if 0 <= index < len(ids) else None

    def name(self, device):
        unique_id = self.unique_id(device)
        try:
            return self._name(unique_id) if unique_id else None
        except Exception:  # noqa: BLE001 - AVFoundation not available
            return None

    def list_modes(self, device):
        unique_id = self.unique_id(device)
        try:
            return self._modes(unique_id) if unique_id else []
        except Exception:  # noqa: BLE001 - AVFoundation not available
            return []

    def read_controls(self, device):
        """The camera's controls in ``controls.parse_controls`` form; {} if none."""
        unique_id = self.unique_id(device)
        if not unique_id:
            return {}
        cmio = self.cmio
        objects = cmio.controls(unique_id)
        out = {}
        for name, cls in VALUE_CLASSES.items():
            obj = objects.get(cls)
            value = None if obj is None else cmio.value(obj)
            span = None if obj is None else cmio.value_range(obj)
            if value is None or span is None or not span[0] < span[1]:
                continue    # absent, or no range to set it in
            out[name] = {"type": "int", "min": int(round(span[0])), "max": int(round(span[1])),
                         "step": 1, "value": int(round(value)), "inactive": False}
        for name, cls in SWITCH_CLASSES.items():
            obj = objects.get(cls)
            auto = None if obj is None else cmio.automatic(obj)
            if auto is None:
                continue
            if name == "auto_exposure":
                out[name] = {"type": "menu", "min": EXPOSURE_MANUAL, "max": EXPOSURE_AUTO,
                             "value": EXPOSURE_AUTO if auto else EXPOSURE_MANUAL,
                             "inactive": False, "menu": dict(EXPOSURE_MENU)}
            else:
                out[name] = {"type": "bool", "min": 0, "max": 1, "step": 1,
                             "value": 1 if auto else 0, "inactive": False}
        for governed, switch in list(GOVERNED.items()) + list(FOLLOWS.items()):
            if governed in out and switch in out:
                on = out[switch]["value"] != (EXPOSURE_MANUAL if switch == "auto_exposure" else 0)
                out[governed]["inactive"] = on
        obj = objects.get(POWER_LINE_CLASS)
        value = None if obj is None else cmio.value(obj)
        if value is not None and int(round(value)) in POWER_LINE_MENU:
            out[POWER_LINE] = {"type": "menu", "min": 0, "max": 2, "value": int(round(value)),
                               "inactive": False, "menu": dict(POWER_LINE_MENU)}
        return out

    def write_control(self, device, name, value):
        """Set one control by its V4L2 name. True if CoreMediaIO took it."""
        unique_id = self.unique_id(device)
        if not unique_id:
            return False
        cmio = self.cmio
        objects = cmio.controls(unique_id)
        if name in SWITCH_CLASSES:
            obj = objects.get(SWITCH_CLASSES[name])
            if obj is None:
                return False
            on = value != EXPOSURE_MANUAL if name == "auto_exposure" else bool(value)
            for follower, switch in FOLLOWS.items():
                other = objects.get(VALUE_CLASSES[follower])
                if switch == name and other is not None and cmio.automatic(other) is not None:
                    cmio.set_automatic(other, on)
            return cmio.set_automatic(obj, on)
        cls = POWER_LINE_CLASS if name == POWER_LINE else VALUE_CLASSES.get(name)
        obj = None if cls is None else objects.get(cls)
        if obj is None:
            return False
        return cmio.set_value(obj, float(value))


class HelperBackend(Backend):
    """``Backend`` for a process that runs for days, such as the host agent.

    Each control read and write is made by a short-lived Python running this
    file. A process that lives through the camera being unplugged and
    plugged back in keeps the control values CoreMediaIO had before: it
    reads them back unchanged, and skips a write of a value it believes the
    camera already has (measured on a Mac with a BRIO, 2026-12-10). A new
    process always sees the camera as it is. Modes and the name come from
    AVFoundation here as in ``Backend``.
    """

    HELPER_TIMEOUT_S = 15
    # A camera just plugged back in can be listed a moment before macOS
    # gives it its controls (seen once, 34 s after a replug): ask again.
    ATTEMPTS = 3
    RETRY_DELAY_S = 0.5

    def _helper_once(self, args):
        try:
            done = subprocess.run([sys.executable, __file__, *args], capture_output=True,
                                  text=True, timeout=self.HELPER_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as err:
            return None, str(err)
        if done.returncode != 0:
            return None, (done.stderr.strip().splitlines() or ["exit %d" % done.returncode])[-1]
        try:
            return json.loads(done.stdout), None
        except ValueError:
            return None, "not JSON: %r" % done.stdout[:80]

    def _helper(self, *args, usable=lambda answer: answer is not None):
        """The helper's answer to ``args``, asked up to ATTEMPTS times; None if never usable."""
        why = None
        for attempt in range(self.ATTEMPTS):
            if attempt:
                time.sleep(self.RETRY_DELAY_S)
            answer, why = self._helper_once(args)
            if usable(answer):
                return answer
            why = why or "answered %r" % (answer,)
        logger.warning("Camera controls helper %s gave no answer after %d tries: %s",
                       " ".join(args[:3]), self.ATTEMPTS, why)
        return None

    def read_controls(self, device):
        unique_id = self.unique_id(device)
        found = self._helper("read", unique_id,
                             usable=lambda answer: isinstance(answer, dict) and bool(answer)) \
            if unique_id else None
        return from_json(found) if isinstance(found, dict) else {}

    def write_control(self, device, name, value):
        unique_id = self.unique_id(device)
        if not unique_id:
            return False
        # A clean False (CoreMediaIO refused the value) is an answer, not a failure.
        return self._helper("write", unique_id, name, json.dumps(value),
                            usable=lambda answer: isinstance(answer, bool)) is True


def from_json(found):
    """read_controls' answer after JSON: a menu's values are ints again."""
    for entry in found.values():
        if isinstance(entry.get("menu"), dict):
            entry["menu"] = {int(value): label for value, label in entry["menu"].items()}
    return found


def _main(argv):
    """``python darwin_camera.py read UNIQUE_ID`` or ``write UNIQUE_ID NAME JSON_VALUE``."""
    op, unique_id = argv[1], argv[2]
    backend = Backend(lambda: [unique_id])
    if op == "read":
        print(json.dumps(backend.read_controls("avfoundation:0")))
    elif op == "write":
        print(json.dumps(backend.write_control("avfoundation:0", argv[3], json.loads(argv[4]))))
    else:
        raise SystemExit("unknown operation %r" % op)


if __name__ == "__main__":
    _main(sys.argv)
