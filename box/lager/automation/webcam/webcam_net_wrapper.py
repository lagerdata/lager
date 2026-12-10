# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Webcam Net wrapper class for the lager Python API.

Provides clean access to webcam streaming from Python scripts.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlencode

from ...devices.video_id import resolve_video_device
from . import controls as _controls
# Import the webcam service
from .service import WebcamService

# How long snapshot() waits for the streamer's answer. The streamer itself
# waits up to 5 s for a first frame after opening the camera, and up to 20 s
# for a full-resolution still, which reopens the camera twice.
SNAPSHOT_TIMEOUT = 10.0
STILL_TIMEOUT = 30.0


class WebcamNetWrapper:
    """
    Represents a webcam net configuration.

    Provides clean API for controlling webcam streams from Python scripts.

    Example:
        from lager import Net, NetType

        # Get the webcam net
        webcam = Net.get('camera1', NetType.Webcam)

        # Start streaming
        result = webcam.start(box_ip='<BOX_IP>')
        print(f"Stream URL: {result['url']}")

        # Get stream info
        info = webcam.get_info(box_ip='<BOX_IP>')

        # Look at the bench while the stream runs
        image = webcam.frame()          # numpy BGR array, as the camera sees it

        # A close look at one part, at the camera's full resolution
        jpeg = webcam.snapshot(region=(0.5, 0.3, 0.7, 0.5), full_res=True)

        # Stop streaming
        webcam.stop()
    """

    def __init__(self, name: str, net_config: dict):
        """
        Initialize webcam net.

        Args:
            name: Net name
            net_config: Net configuration dict from saved_nets.json
        """
        self.name = name
        self.type = 'Webcam'  # For compatibility with Net API
        self._config = net_config

        # Extract video device path from channel or pin
        device = net_config.get('channel') or net_config.get('pin')
        if isinstance(device, int):
            self._saved_device = f'/dev/video{device}'
        else:
            self._saved_device = device or '/dev/video0'

        # Create service instance
        self._service = WebcamService()
        # What the last snapshot() showed: see snapshot().
        self.last_frame: Optional[Dict[str, Any]] = None
        # What the last record() wrote: see record().
        self.last_video: Optional[Dict[str, Any]] = None

    @property
    def video_device(self) -> str:
        """The camera's /dev/video node now, which can differ from the saved one.

        Resolved on use, so getting the net works while the camera is unplugged.
        """
        return resolve_video_device(self._config.get('address'), self._saved_device)

    def start(self, box_ip: str) -> Dict[str, any]:
        """
        Start webcam stream.

        Args:
            box_ip: Lager Box IP address for URL generation

        Returns:
            dict with keys:
                - url: Full stream URL
                - port: Port number for the stream
                - already_running: Boolean indicating if stream was already active
        """
        return self._service.start_stream(self.name, self.video_device, box_ip,
                                          source='api')

    def stop(self) -> bool:
        """
        Stop webcam stream.

        Returns:
            bool: True if stopped successfully, False if not running
        """
        return self._service.stop_stream(self.name)

    def get_info(self, box_ip: str) -> Optional[Dict[str, any]]:
        """
        Get stream information.

        Args:
            box_ip: Lager Box IP address

        Returns:
            dict or None: Stream info dict or None if not running
        """
        return self._service.get_stream_info(self.name, box_ip)

    def get_url(self, box_ip: str) -> Optional[str]:
        """
        Get stream URL.

        Args:
            box_ip: Lager Box IP address

        Returns:
            str or None: Stream URL or None if not running
        """
        return self._service.get_stream_url(self.name, box_ip)

    def is_active(self) -> bool:
        """
        Check if stream is currently active.

        Returns:
            bool: True if stream is running
        """
        active_streams = self._service.get_active_streams()
        return self.name in active_streams

    # ---------- frames ----------

    def _stream_port(self) -> int:
        stream = self._service.state.get_stream(self.name)
        if not stream or not self._service._is_process_alive(stream["pid"]):
            raise RuntimeError(
                f"Webcam stream '{self.name}' is not running. Start it first "
                f"with start(box_ip=...).")
        return stream["port"]

    def snapshot(self, raw: bool = False, *, region: Optional[Sequence[float]] = None,
                 center: Optional[Sequence[float]] = None, zoom: Optional[float] = None,
                 max_size: Optional[int] = None, grid: bool = False, fresh: bool = False,
                 full_res: bool = False) -> bytes:
        """
        One JPEG frame from the running stream.

        Taken from the stream's own capture, so it never competes with the
        stream (or a browser watching it) for the camera. With no options it
        is the picture the viewer shows. It always shows the view as it is
        now: a snapshot right after set_view() waits for a frame made with
        the new view.

        ``region`` (or ``center`` with ``zoom``), ``max_size``, ``grid`` and
        ``full_res`` make a still of its own and leave the stream's view
        alone. Such a still keeps the camera's pixels: it is never scaled up,
        as the stream's zoom is.

        Args:
            raw: True for the frame as the camera delivered it; False for the
                picture the viewer shows, after its rotation, flips and zoom.
            region: (x1, y1, x2, y2), the part of the picture to keep, as
                fractions of it from the top left; whatever the stream is
                zoomed to. Not with ``raw``.
            center, zoom: another way to give the region: the part ``zoom``
                times closer (1 to 32) about the point ``center`` (x, y).
            max_size: scale the still down to this many pixels on its longer
                side.
            grid: draw a coordinate grid over the still, labeled in the
                fractions ``region`` and set_view() take. Not with ``raw``.
            fresh: wait for a frame the camera exposed after this call, for
                a look at what a change just made to the device did.
            full_res: take the frame in the camera's largest mode of the
                stream's aspect ratio. The stream delivers nothing for the 2
                to 4 seconds that takes, and then goes on in its own mode.

        Returns:
            bytes: the JPEG. ``last_frame`` then describes it: ``width``,
            ``height``, the ``region`` it shows, the ``source`` picture's
            size, ``scale`` (above 1 when the stream's zoom scaled it up),
            and the frame's ``seq`` and ``age`` in seconds.

        Raises:
            ValueError: for a region or size that cannot be used
            RuntimeError: if the stream is not running or has no frame yet,
                or was started by a box version without these options
        """
        self.last_frame = None
        query = _controls.still_query(
            region=_controls.still_region(region, center, zoom), max_size=max_size,
            grid=grid, fresh=fresh, full_res=full_res, raw=raw)
        url = f"http://127.0.0.1:{self._stream_port()}/snapshot"
        if query:
            url += "?" + urlencode(query)
        try:
            timeout = STILL_TIMEOUT if full_res else SNAPSHOT_TIMEOUT
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                self.last_frame = _json_header(resp.headers.get("X-Lager-Frame"))
                jpeg = resp.read()
        except urllib.error.HTTPError as err:
            reason = err.read().decode("utf-8", "replace").strip()
            if err.code == 400:
                raise ValueError(reason or "the stream refused that snapshot") from err
            raise RuntimeError(
                f"Webcam stream '{self.name}' has no frame (HTTP {err.code}"
                f"{': ' + reason if reason else ''}); is the camera delivering?") from err
        except (urllib.error.URLError, OSError) as err:
            raise RuntimeError(f"Webcam stream '{self.name}' did not answer: {err}") from err
        if self.last_frame is None and _controls.needs_still_support(query):
            raise RuntimeError(self._older_stream("snapshot options"))
        return jpeg

    def _older_stream(self, lacks: str) -> str:
        return (f"Webcam stream '{self.name}' was started by an older box version "
                f"that has no {lacks}; stop() it and start() it again.")

    def record(self, duration: float = 5.0, path: Optional[str] = None, *,
               fps: Optional[float] = None, max_size: Optional[int] = None) -> str:
        """
        Record ``duration`` seconds of what the stream shows to an .mp4 file.

        The video is MPEG-4, with one frame every 1/fps seconds whatever the
        camera delivers: a camera that is slower has its frames repeated, so
        the video keeps the time of the scene. The call returns when the
        recording is over. One recording runs at a time on a stream.

        Without ``path`` the file is ``<net>.mp4`` in the run's output
        folder (``lager.output_dir()``), where ``lager python --download``
        finds it. A file that is already there is replaced.

        Args:
            duration: seconds to record, 0.5 to 60
            path: the file to write
            fps: frames per second, 1 to 60; the rate of the stream's mode,
                up to 30, when not given
            max_size: the video's longer side in pixels; 640 when not given.
                A larger picture is scaled down to it.

        Returns:
            str: the path written. ``last_video`` then describes the video:
            ``width``, ``height``, ``fps``, ``frames``, ``camera_frames``,
            ``stalled_s``, ``duration_s``, ``truncated`` and ``codec``.
            ``camera_frames`` is how many different frames of the camera
            the video holds, and ``stalled_s`` the longest time with no new
            one. ``truncated`` is None, or why the video is shorter than
            ``duration``: ``"size"`` when the file reached 64 MB and the
            recording stopped there, ``"slow"`` when the box did not encode
            every frame in time, so that the video plays fast. For either,
            record at a lower ``fps`` or ``max_size``.

        Raises:
            ValueError: for a duration, rate or size that cannot be used
            FileNotFoundError: if the folder of ``path`` does not exist
            RuntimeError: if the stream is not running, its camera delivers
                no frame, it is already recording, or it was started by a
                box version without recording
        """
        self.last_video = None
        query = _controls.record_query(duration, fps, max_size)
        url = f"http://127.0.0.1:{self._stream_port()}/record?{urlencode(query)}"
        if path is None:
            from ... import output_dir
            path = os.path.join(output_dir(), f"{self.name}.mp4")
        folder = os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(folder):
            # Before the recording, which takes its whole length.
            raise FileNotFoundError(f"The folder for the video does not exist: {folder}")
        try:
            with urllib.request.urlopen(
                    url, timeout=float(query["duration"]) + _controls.RECORD_WAIT_S) as resp:
                described = _json_header(resp.headers.get("X-Lager-Video"))
                video = resp.read()
        except urllib.error.HTTPError as err:
            reason = err.read().decode("utf-8", "replace").strip()
            if err.code == 400:
                raise ValueError(reason or "the stream refused that recording") from err
            if err.code == 404:
                raise RuntimeError(self._older_stream("recording")) from err
            raise RuntimeError(
                f"Webcam stream '{self.name}' did not record (HTTP {err.code}"
                f"{': ' + reason if reason else ''})") from err
        except (urllib.error.URLError, OSError) as err:
            raise RuntimeError(f"Webcam stream '{self.name}' did not answer: {err}") from err
        if described is None:
            raise RuntimeError(f"Webcam stream '{self.name}' did not describe its video")
        with open(path, "wb") as f:
            f.write(video)
        self.last_video = described
        return path

    def frame(self, raw: bool = True):
        """
        One frame from the running stream, decoded for analysis.

        Args:
            raw: True (the default) for the frame as the camera delivered it,
                before the viewer's rotation, flips and zoom.

        Returns:
            numpy.ndarray: height x width x 3, BGR, as OpenCV uses
        """
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(self.snapshot(raw=raw), dtype=np.uint8),
                             cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError(f"Webcam stream '{self.name}' sent a frame that does not decode")
        return image

    # ---------- view ----------

    def view(self) -> Dict[str, Any]:
        """
        The stream's zoom, pan and orientation.

        Returns:
            dict: ``zoom`` (1 to 4), ``x`` and ``y`` (the center of what is
            on screen), ``region`` ({"x1", "y1", "x2", "y2"}, the part of the
            picture on screen), ``rotate``, ``flip_h``, ``flip_v``, and the
            picture's ``width`` and ``height`` in pixels (None before the
            first frame). Positions are fractions of the picture from its
            top left.

        Raises:
            RuntimeError: if the stream is not running
        """
        return self._view_request()

    def set_view(self, **changes) -> Dict[str, Any]:
        """
        Change the stream's zoom, pan and orientation in one step.

        Every viewer of the stream sees the change, and it is kept for the
        net. To look at part of the picture without moving the stream, use
        snapshot(region=...).

        Example:
            webcam.set_view(zoom=4, x=0.59, y=0.41)     # zoom in on a point
            webcam.set_view(region=(0.5, 0.3, 0.7, 0.5))
            webcam.set_view(dx=0.5)                     # half a screen right
            webcam.set_view(reset=True)

        Args:
            **changes: any of ``zoom``; ``zoom_by`` (a factor); ``x``, ``y``
                (the center); ``dx``, ``dy`` (a move, in widths and heights
                of what is on screen); ``region`` (x1, y1, x2, y2);
                ``rotate`` (0, 90, 180, 270); ``flip_h``; ``flip_v``;
                ``reset`` (True for 1x and the middle)

        Returns:
            dict: the view as view() gives it, and ``clamped``: the fields
            that were pulled into range (a zoom past 4, a center too near
            an edge for the zoom).

        Raises:
            ValueError: for a field or value the stream cannot apply;
                nothing changes
            RuntimeError: if the stream is not running
        """
        if "region" in changes and changes["region"] is not None:
            changes["region"] = list(changes["region"])
        return self._view_request(changes)

    def _view_request(self, changes: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        base = f"http://127.0.0.1:{self._stream_port()}"
        if changes is None:
            request = urllib.request.Request(base + "/api/view")
        else:
            # default=float: a script's numbers are often numpy's.
            request = urllib.request.Request(
                base + "/api/view/set", data=json.dumps(changes, default=float).encode(),
                method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=SNAPSHOT_TIMEOUT) as resp:
                view = json.loads(resp.read())
        except urllib.error.HTTPError as err:
            if err.code == 400:
                try:
                    reason = json.loads(err.read()).get("error")
                except ValueError:
                    reason = None
                raise ValueError(reason or "the stream refused that view") from err
            if err.code == 404:
                raise RuntimeError(self._older_stream("view control")) from err
            raise RuntimeError(
                f"Webcam stream '{self.name}' answered HTTP {err.code} for its view") from err
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise RuntimeError(f"Webcam stream '{self.name}' did not answer: {err}") from err
        for key in ("success", "seq"):
            view.pop(key, None)
        return view

    # ---------- camera controls ----------

    def controls(self) -> Dict[str, Dict[str, Any]]:
        """
        The camera's image controls, each with its value and range.

        Only what this camera has: exposure, gain, white balance, focus,
        brightness, contrast, saturation, hue, gamma, sharpness,
        backlight_compensation, power_line_frequency. A value an auto mode can
        take over carries ``auto`` (True, False, or None when the camera has
        no auto mode for it); power_line_frequency carries ``options``.
        Works whether or not the stream is running.
        """
        return _controls.describe_controls(self.video_device)

    def set_control(self, name: str, value) -> bool:
        """
        Set one camera control, and keep it for this net.

        The value is re-applied each time the stream starts, so it survives
        a stream restart and a camera that forgets its settings when it loses
        power. Works whether or not the stream is running.

        Args:
            name: exposure_auto, exposure, gain, white_balance_auto,
                white_balance_temperature, focus_auto, focus, brightness,
                contrast, saturation, hue, gamma, sharpness,
                backlight_compensation or power_line_frequency
            value: a bool for the *_auto switches, else a number in the
                camera's range (it is clamped to it); power_line_frequency
                takes one of its ``options``

        Returns:
            bool: True if the camera took the value
        """
        if name not in _controls.CONTROL_NAMES:
            raise ValueError(f"unknown control {name!r}; "
                             f"one of: {', '.join(_controls.CONTROL_NAMES)}")
        if name in _controls.SWITCHES:
            value = bool(value)
        parsed = _controls.read_controls(self.video_device)
        ok = _controls.set_control(self.video_device, name, value, controls=parsed)
        if ok:
            self._service.state.save_controls(self.name, _controls.as_saved(parsed, {name: value}))
        return ok

    def lock_controls(self, **overrides) -> Dict[str, Any]:
        """
        Fix every image control, for pictures that compare frame to frame.

        Turns auto exposure, auto white balance and autofocus off, keeps
        every other control at its current value unless overridden, and saves
        the lot for this net so each stream start puts it back. Then reads the
        camera back.

        Example:
            webcam.lock_controls(exposure=312, white_balance_temperature=4600)

        Args:
            **overrides: control name -> value, as set_control takes them

        Returns:
            dict: ``ok`` (True if every control reads back as wanted) and
            ``controls``: {name: {"wanted", "actual"}}. A value outside the
            camera's range is clamped, so it reads back different and ``ok``
            is False; the clamped value is the one saved.
        """
        parsed = _controls.read_controls(self.video_device)
        if not parsed:
            raise RuntimeError(
                f"Could not read the controls of {self.video_device} "
                f"(is the camera plugged in, and v4l2-ctl installed?)")
        wanted = _controls.lock_values(parsed, overrides)
        _controls.apply_controls(self.video_device, wanted)
        self._service.state.save_controls(self.name, _controls.as_saved(parsed, wanted))
        report, ok = _controls.compare(wanted, _controls.read_values(self.video_device))
        return {"ok": ok, "controls": report}

    def get_config(self) -> dict:
        """Get the raw net configuration dict."""
        return self._config.copy()

    def __str__(self):
        return f'<WebcamNetWrapper name="{self.name}" device="{self._saved_device}">'

    def __repr__(self):
        return str(self)


def _json_header(value: Optional[str]) -> Optional[Dict[str, Any]]:
    """A JSON header of the streamer's (X-Lager-Frame, X-Lager-Video) as a
    dict; None when the streamer sent none."""
    try:
        frame = json.loads(value)
    except (TypeError, ValueError):
        return None
    return frame if isinstance(frame, dict) else None
