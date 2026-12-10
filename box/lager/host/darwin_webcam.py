# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Webcams for a macOS host agent, through AVFoundation.

On a Linux Box a webcam net's camera is a ``/dev/videoN`` node, found again
from the net's address in sysfs (``lager.devices.video_id``), and its stream
is an OpenCV process in the container. On a Mac the stream runs here, and a
camera is an index among AVFoundation's video devices, which is how OpenCV
opens one on macOS. This module finds that index from the same addresses a
Linux net stores, plus one only a Mac has:

    USB0::0x<vid>::0x<pid>::<serial>::INSTR  # a camera with a serial
    usb-port:<port path>                     # the Linux name of its USB port
    avfoundation:<unique ID>                 # any camera, the built-in one too

A USB camera's AVFoundation ID starts with its USB location ID (UVC cameras
report ``0x<location><vid><pid>``, the location without leading zeros), and the location is turned into the same
port path a Linux Box records (``lager.host.darwin_scan.sysfs_name``).

``install`` points the Box's webcam service and lookups at this. Only the
agent calls it.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys

logger = logging.getLogger(__name__)

ADDRESS_PREFIX = "avfoundation:"
CAPTURE_PREFIX = "avfoundation:"  # the service's device: "avfoundation:<index>"
# The location is written without its leading zeros (a BRIO on location
# 0x01200000 is 0x1200000046d085e); the vendor and product are always 4 digits.
_UVC_ID = re.compile(r"0x([0-9a-f]{1,8})([0-9a-f]{4})([0-9a-f]{4})", re.IGNORECASE)
_MODEL_ID = re.compile(r"VendorID_(\d+)\s+ProductID_(\d+)")
_VISA = re.compile(r"USB0::0x([0-9a-f]{4})::0x([0-9a-f]{4})::([^:]*)::INSTR", re.IGNORECASE)


def _list_devices():
    """AVFoundation's video devices, in the order OpenCV indexes them.

    OpenCV (``cap_avfoundation_mac.mm``) takes the video devices, then the
    muxed ones, and sorts them by ``uniqueID`` with ``NSString compare:``
    before it opens index N. Sorted the same way here, with the same
    comparison, so ``avfoundation:<N>`` is the camera this module chose.
    """
    import functools

    import AVFoundation

    devices = []
    for media in (AVFoundation.AVMediaTypeVideo, AVFoundation.AVMediaTypeMuxed):
        devices.extend(AVFoundation.AVCaptureDevice.devicesWithMediaType_(media) or ())
    devices.sort(key=functools.cmp_to_key(
        lambda a, b: a.uniqueID().compare_(b.uniqueID())))
    return [{"unique_id": str(device.uniqueID()),
             "name": str(device.localizedName()),
             "model": str(device.modelID() or "")} for device in devices]


def unique_ids(list_devices=None):
    """Each camera's AVFoundation unique ID, at its OpenCV index.

    For a stream to find its camera again after it was unplugged: the index
    is a place in this order, so another camera can be at the old index then.
    """
    return [device["unique_id"] for device in (list_devices or _list_devices)()]


def describe(devices):
    """Each camera with its index, and the USB identity its IDs carry."""
    cameras = []
    for index, device in enumerate(devices):
        camera = dict(device, index=index, vid=None, pid=None, location=None, port_path=None)
        match = _UVC_ID.fullmatch(device.get("unique_id") or "")
        if match:
            camera["location"] = "%08x" % int(match.group(1), 16)
            camera["vid"], camera["pid"] = match.group(2).lower(), match.group(3).lower()
        model = _MODEL_ID.search(device.get("model") or "")
        if model:
            camera["vid"] = "%04x" % int(model.group(1))
            camera["pid"] = "%04x" % int(model.group(2))
        if camera["location"]:
            from .darwin_scan import sysfs_name

            camera["port_path"] = sysfs_name(int(camera["location"], 16))
        cameras.append(camera)
    return cameras


def cameras(list_devices=None):
    return describe((list_devices or _list_devices)())


def _usb_location(vid, pid, serial):
    """The location ID of the USB device with this identity, if one is attached."""
    from .darwin_usb import enumerate_usb_devices

    found = enumerate_usb_devices(vid=vid, pid=pid, serial=serial)
    return [device["sysfs_name"] for device in found]


def _choices(found):
    if not found:
        return "this Mac has no camera AVFoundation can open"
    return "cameras on this Mac: " + "; ".join(
        "%s (%s%s)" % (c["name"], ADDRESS_PREFIX, c["unique_id"]) for c in found)


def resolve(address, saved, list_devices=None, usb_location=_usb_location):
    """The service's device for a webcam net: ``avfoundation:<index>``.

    Raises ``VideoDeviceNotFound``, naming the cameras that are here, when the
    address names no camera on this Mac. A saved ``/dev/videoN`` means nothing
    on a Mac, so a net whose address cannot pick one camera is refused rather
    than given whichever camera is first.
    """
    from lager.devices.video_id import PORT_ADDRESS_PREFIX, VideoDeviceNotFound

    found = cameras(list_devices)
    address = address or ""

    def pick(matches, wanted):
        if len(matches) == 1:
            return CAPTURE_PREFIX + str(matches[0]["index"])
        if matches:
            raise VideoDeviceNotFound(
                "%d cameras match %s; give the net an %s<unique ID> address (%s)"
                % (len(matches), wanted, ADDRESS_PREFIX, _choices(found)))
        raise VideoDeviceNotFound("No camera matches %s; %s" % (wanted, _choices(found)))

    if address.startswith(ADDRESS_PREFIX):
        unique_id = address[len(ADDRESS_PREFIX):]
        return pick([c for c in found if c["unique_id"] == unique_id], address)
    if address.startswith(PORT_ADDRESS_PREFIX):
        port = address[len(PORT_ADDRESS_PREFIX):]
        return pick([c for c in found if c["port_path"] == port], "USB port %s" % port)
    match = _VISA.fullmatch(address)
    if match and match.group(3):
        vid, pid, serial = match.group(1).lower(), match.group(2).lower(), match.group(3)
        locations = set(usb_location(vid, pid, serial))
        return pick([c for c in found if c["location"] in locations
                     and (c["vid"], c["pid"]) == (vid, pid)], address)
    if match:
        vid, pid = match.group(1).lower(), match.group(2).lower()
        return pick([c for c in found if (c["vid"], c["pid"]) == (vid, pid)], address)
    raise VideoDeviceNotFound(
        "A camera on a Mac is found by the net's address, not by %s; set the "
        "address to one of: %s" % (saved, _choices(found)))


def _alive(pid, port=None) -> bool:
    """``WebcamService._is_process_alive`` without /proc: from ``ps``."""
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    if port is None:
        return True
    try:
        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                 capture_output=True, text=True, timeout=2.0).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    return f"webcam_stream_{port}.py" in command


def _device_exists(video_device) -> bool:
    if video_device.startswith(CAPTURE_PREFIX):
        return video_device[len(CAPTURE_PREFIX):].isdigit()
    return os.path.exists(video_device)


def install(bind="127.0.0.1") -> None:
    """Point the webcam service and the camera lookups at this Mac.

    Streams listen where the agent listens: this Mac only for a local Box.
    """
    from lager.automation.webcam import service, webcam_net_wrapper
    from lager.devices import video_id

    from .darwin_debug import is_loopback

    from lager.automation.webcam import controls

    from .darwin_camera import HelperBackend

    # A script's webcam net runs here (hostlink.net_proxy): its controls(),
    # set_control() and lock_controls() reach the camera through CoreMediaIO,
    # each from a short-lived helper, since this process outlives the
    # camera being unplugged (see HelperBackend).
    controls.BACKENDS[CAPTURE_PREFIX] = HelperBackend(unique_ids)
    service.STREAM_BIND = "127.0.0.1" if is_loopback(bind) else "0.0.0.0"
    service.STREAM_PYTHON = sys.executable
    service.device_exists = _device_exists
    service.WebcamService._is_process_alive = staticmethod(_alive)
    video_id.resolve_video_device = resolve
    webcam_net_wrapper.resolve_video_device = resolve
