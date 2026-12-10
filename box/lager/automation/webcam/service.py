# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.webcam.service

Webcam streaming service using OpenCV and Flask.
Manages multiple concurrent webcam streams with unique ports.
"""

import json
import os
import shlex
import subprocess
import signal
import time
from pathlib import Path
from typing import Dict, Optional, List

# State file path: one record per running stream, removed when it stops.
STATE_FILE = Path("/etc/lager/webcam_streams.json")
# What the user set for each net -- camera controls, mode, view, zoom --
# kept apart from the stream records so it outlives a stopped stream.
SETTINGS_FILE = Path("/etc/lager/webcam_settings.json")
# Cameras get one port each from here up. Chosen when the oscilloscope UI held
# 8081 and its daemon 8082-8085; the scope has since moved behind port 9000 and
# freed that range, but the base stays put so a deployed box's camera URLs keep
# working across an update.
BASE_PORT = 8086
# Where a stream listens, and the Python that runs it. A Linux Box listens on
# every interface and runs the container's python3; the macOS host agent sets
# its own (lager.host.darwin_webcam).
STREAM_BIND = "0.0.0.0"
STREAM_PYTHON = "python3"
# How long start_stream waits for a new stream to accept connections.
STREAM_READY_TIMEOUT_S = 10.0


def _log_tail(port: int, lines: int = 5) -> str:
    """The last lines of a stream's log, for an error about it."""
    try:
        with open(f"/tmp/webcam_stream_{port}.log", "r") as f:
            tail = [line.strip() for line in f.readlines()[-lines:] if line.strip()]
    except OSError:
        return "no log"
    return " | ".join(tail) or "the log is empty"


def device_exists(video_device: str) -> bool:
    """Whether the camera to stream is there. Replaced on macOS, where a
    camera is an AVFoundation index rather than a device node."""
    return os.path.exists(video_device)


def stream_host() -> str:
    """Where this process reaches a running stream's port."""
    return "127.0.0.1"


class WebcamStreamState:
    """Manages the state of active webcam streams, and each net's settings."""

    def __init__(self, state_file: Path = STATE_FILE, settings_file: Optional[Path] = None):
        self.state_file = state_file
        # Beside the state file unless given, so a test's temp state file
        # never reaches the box's real settings.
        self.settings_file = (settings_file if settings_file is not None
                              else state_file.with_name(SETTINGS_FILE.name))
        self._ensure_state_file()

    def _ensure_state_file(self):
        """Ensure state file and directory exist."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.state_file.exists():
            self.state_file.write_text(json.dumps({}))

    def load(self) -> Dict:
        """Load stream state from file."""
        try:
            return json.loads(self.state_file.read_text())
        except (json.JSONDecodeError, FileNotFoundError):
            return {}

    def save(self, state: Dict):
        """Save stream state to file."""
        self.state_file.write_text(json.dumps(state, indent=2))

    def add_stream(self, net_name: str, video_device: str, port: int, pid: int,
                   source: Optional[str] = None, started_by: Optional[str] = None):
        """Add a new active stream.

        ``source`` records which surface started the stream (``cli``, ``api``,
        a control plane's dashboard, ...) and ``started_by`` the user that
        surface attributed it to. Both are informational — every surface can
        stop every stream — but they let each one label streams it did not
        start. Older state files predate the keys, so readers must ``.get``.

        No camera settings go in the record: those live in the settings
        file, and a stream applies only what the user set there.
        """
        state = self.load()
        state[net_name] = {
            "video_device": video_device,
            "port": port,
            "pid": pid,
            "started_at": time.time(),
            "source": source,
            "started_by": started_by,
        }
        self.save(state)

    def remove_stream(self, net_name: str):
        """Remove a stream from state. Its net's settings are kept."""
        state = self.load()
        if net_name in state:
            del state[net_name]
            self.save(state)

    def rename_stream(self, old_name: str, new_name: str) -> bool:
        """
        Rename a stream in the state, and move its net's settings with it.

        Args:
            old_name: Current stream name
            new_name: New stream name

        Returns:
            True if renamed successfully, False if stream not found
        """
        settings = self.load_settings()
        if old_name in settings:
            settings[new_name] = settings.pop(old_name)
            self.save_settings(settings)

        state = self.load()
        if old_name not in state:
            return False

        # Move the stream data to the new name
        state[new_name] = state[old_name]
        del state[old_name]
        self.save(state)
        return True

    def get_stream(self, net_name: str) -> Optional[Dict]:
        """Get stream info by net name."""
        state = self.load()
        return state.get(net_name)

    def get_all_streams(self) -> Dict:
        """Get all active streams."""
        return self.load()

    def allocate_port(self) -> int:
        """Find next available port starting from BASE_PORT."""
        state = self.load()
        used_ports = {info["port"] for info in state.values()}

        port = BASE_PORT
        while port in used_ports:
            port += 1

        return port

    # ---------- settings ----------

    def load_settings(self) -> Dict:
        """Every net's settings, or {} if there are none yet."""
        try:
            settings = json.loads(self.settings_file.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
        return settings if isinstance(settings, dict) else {}

    def save_settings(self, settings: Dict):
        """Write the settings file whole, through a rename, so a reader
        never sees half of it."""
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_file.with_name(self.settings_file.name + ".tmp")
        tmp.write_text(json.dumps(settings, indent=2))
        os.replace(tmp, self.settings_file)

    def get_settings(self, net_name: str) -> Dict:
        """One net's settings: any of ``controls``, ``mode``, ``view``, ``zoom``."""
        entry = self.load_settings().get(net_name)
        return entry if isinstance(entry, dict) else {}

    def save_controls(self, net_name: str, values: Dict):
        """Merge camera control values into a net's saved ``controls``."""
        settings = self.load_settings()
        entry = settings.get(net_name)
        entry = entry if isinstance(entry, dict) else {}
        saved = entry.get("controls")
        saved = dict(saved) if isinstance(saved, dict) else {}
        saved.update(values)
        entry["controls"] = saved
        settings[net_name] = entry
        self.save_settings(settings)


class WebcamService:
    """Manages webcam streaming using OpenCV and a simple HTTP server."""

    def __init__(self):
        self.state = WebcamStreamState()

    def start_stream(self, net_name: str, video_device: str, box_ip: str,
                     source: Optional[str] = None, started_by: Optional[str] = None) -> Dict:
        """
        Start a webcam stream for a given net.

        Args:
            net_name: Name of the net (e.g., "camera1")
            video_device: Video device path (e.g., "/dev/video0")
            box_ip: IP address of the Box
            source: Surface that started the stream ("cli", "api", ...);
                recorded in the stream state for other surfaces to show.
            started_by: User the starting surface attributes the stream to.

        Returns:
            Dict with 'url' and 'port' keys

        Raises:
            RuntimeError: If stream is already running or device not found
        """
        # Check if already running for this net name
        existing = self.state.get_stream(net_name)
        if existing:
            pid = existing["pid"]
            if self._is_process_alive(pid, existing.get("port")):
                return {
                    "url": f"http://{box_ip}:{existing['port']}/",
                    "port": existing["port"],
                    "already_running": True
                }
            else:
                # Process died, clean up
                self.state.remove_stream(net_name)

        # Check if device is already in use by another stream
        all_streams = self.state.get_all_streams()
        for stream_net_name, stream_info in all_streams.items():
            if stream_info["video_device"] == video_device:
                # Check if that stream is still alive
                if self._is_process_alive(stream_info["pid"], stream_info.get("port")):
                    raise RuntimeError(
                        f"Video device {video_device} is already in use by stream '{stream_net_name}' "
                        f"on port {stream_info['port']}. Stop that stream first or use a different device."
                    )
                else:
                    # Dead stream, clean it up
                    self.state.remove_stream(stream_net_name)

        # Validate video device exists
        if not device_exists(video_device):
            raise RuntimeError(f"Video device {video_device} not found")

        # Allocate port
        port = self.state.allocate_port()

        # Start streaming process
        pid = self._start_streaming_process(video_device, port, net_name, box_ip)

        # Save state
        self.state.add_stream(net_name, video_device, port, pid,
                              source=source, started_by=started_by)

        # Return once the stream answers, so a snapshot sent right after
        # start reaches it. A Mac's stream takes longer than a second to
        # load OpenCV and AVFoundation.
        self._wait_until_serving(port, pid)

        return {
            "url": f"http://{box_ip}:{port}/",
            "port": port,
            "already_running": False
        }

    def _wait_until_serving(self, port: int, pid: int, timeout: float = STREAM_READY_TIMEOUT_S) -> None:
        """Wait until the stream on ``port`` accepts a connection.

        Raises RuntimeError, with the end of the stream's log, when its
        process ends first. A stream still not listening at ``timeout`` is
        left to come up: the caller's next request reports it if not.
        """
        import socket

        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with socket.create_connection((stream_host(), port), timeout=0.5):
                    return
            except OSError:
                pass
            if not self._is_process_alive(pid, port):
                raise RuntimeError("The webcam stream on port %d ended as it started: %s"
                                   % (port, _log_tail(port)))
            time.sleep(0.1)

    def stop_stream(self, net_name: str) -> bool:
        """
        Stop a webcam stream.

        Args:
            net_name: Name of the net

        Returns:
            True if stopped successfully, False if not running
        """
        stream_info = self.state.get_stream(net_name)
        if not stream_info:
            return False

        pid = stream_info["pid"]
        port = stream_info["port"]

        # Signal the pid only while it is still this stream: after a container
        # restart it can belong to anything, including a lager service.
        try:
            if self._is_process_alive(pid, port):
                os.kill(pid, signal.SIGTERM)
                # Wait a bit for graceful shutdown
                time.sleep(0.5)
                # Force kill if still alive
                if self._is_process_alive(pid, port):
                    os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # Already dead

        # Clean up temporary script file
        script_path = f"/tmp/webcam_stream_{port}.py"
        try:
            os.remove(script_path)
        except FileNotFoundError:
            pass

        # Remove from state
        self.state.remove_stream(net_name)

        return True

    def get_stream_url(self, net_name: str, box_ip: str) -> Optional[str]:
        """
        Get the URL for an active stream.

        Args:
            net_name: Name of the net
            box_ip: IP address of the Box

        Returns:
            URL string or None if not running
        """
        stream_info = self.state.get_stream(net_name)
        if not stream_info:
            return None

        # Verify process is still alive
        if not self._is_process_alive(stream_info["pid"], stream_info.get("port")):
            # Clean up dead stream
            self.state.remove_stream(net_name)
            return None

        return f"http://{box_ip}:{stream_info['port']}/"

    def get_stream_info(self, net_name: str, box_ip: str) -> Optional[Dict]:
        """
        Get stream information including URL, port, and device.

        Args:
            net_name: Name of the net
            box_ip: IP address of the Box

        Returns:
            dict or None: Stream info dict with 'url', 'port', 'video_device',
            'source' and 'started_by' keys, or None if not running
        """
        self.cleanup_dead_streams()

        url = self.get_stream_url(net_name, box_ip)
        if not url:
            return None

        stream_data = self.state.get_stream(net_name)
        return {
            "url": url,
            "port": stream_data["port"],
            "video_device": stream_data["video_device"],
            "source": stream_data.get("source"),
            "started_by": stream_data.get("started_by"),
        }

    def _start_streaming_process(self, video_device: str, port: int, net_name: str, box_ip: str) -> int:
        """
        Start the webcam streaming process.
        This runs directly as we're already inside the container.

        Returns:
            PID of the started process
        """
        # The viewer page's files, under lager/static/webcam/ beside the
        # scope page's. The Dockerfile copies the whole static/ tree.
        static_dir = str(Path(__file__).resolve().parents[2] / "static" / "webcam")
        controls_path = str(Path(__file__).resolve().with_name("controls.py"))
        video_id_path = str(Path(__file__).resolve().parents[2] / "devices" / "video_id.py")
        darwin_webcam_path = str(Path(__file__).resolve().parents[2] / "host" / "darwin_webcam.py")
        darwin_camera_path = str(Path(__file__).resolve().parents[2] / "host" / "darwin_camera.py")
        state_path = str(self.state.state_file)
        bind = STREAM_BIND
        settings_path = str(self.state.settings_file)

        # Create a simple Python script that streams the webcam
        script = f'''
import cv2
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
import sys
import json
import glob
import os
import queue
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

# Current stream info
CURRENT_NET = "{net_name}"
BOX_IP = "{box_ip}"
VIDEO_DEVICE = "{video_device}"
PORT = {port}
STATE_FILE = "{state_path}"
# Each net's controls, mode, view and zoom; kept when the stream stops.
SETTINGS_FILE = "{settings_path}"
# The viewer page: index.html, webcam.css and webcam.js, served as they are.
STATIC_DIR = "{static_dir}"
STATIC_TYPES = {{
    "index.html": "text/html; charset=utf-8",
    "webcam.css": "text/css; charset=utf-8",
    "webcam.js": "text/javascript; charset=utf-8",
}}

# Modes, camera controls and the picture transforms, from a plain module
# beside service.py. Loaded by path: this script runs outside the lager
# package, and the module needs nothing from it.
import importlib.util as _importlib_util
_controls_spec = _importlib_util.spec_from_file_location("webcam_controls", "{controls_path}")
controls = _importlib_util.module_from_spec(_controls_spec)
_controls_spec.loader.exec_module(controls)
# The camera's USB identity, to find it again under another /dev/videoN.
_video_id_spec = _importlib_util.spec_from_file_location("webcam_video_id", "{video_id_path}")
video_id = _importlib_util.module_from_spec(_video_id_spec)
_video_id_spec.loader.exec_module(video_id)

# A camera whose reads fail for this long is gone: unplugged, or reset on
# its USB port. The capture thread lets it go, so that it can come back.
READ_FAIL_S = 2.0
# With no frame for this long, the measured rate is 0, not the last one.
FPS_STALE_S = 2.0

# How to find this camera again if it leaves and comes back under another
# number. Worked out now, while it is here.
# On Linux: its serial, or its USB port. None when no USB camera is behind
# the node.
CAMERA_ADDRESS = (video_id.address_for_node(VIDEO_DEVICE)
                  if VIDEO_DEVICE.startswith("/dev/") else None)
# On a Mac: its AVFoundation unique ID. avfoundation:N is a place in a
# sorted list of the cameras there are, so with this camera unplugged N
# is another camera, such as the Mac's own. None when it cannot be told.
CAMERA_UNIQUE_ID = None
darwin_webcam = None
if VIDEO_DEVICE.startswith("avfoundation:"):
    try:
        _darwin_spec = _importlib_util.spec_from_file_location(
            "webcam_darwin", "{darwin_webcam_path}")
        darwin_webcam = _importlib_util.module_from_spec(_darwin_spec)
        _darwin_spec.loader.exec_module(darwin_webcam)
        CAMERA_UNIQUE_ID = darwin_webcam.unique_ids()[int(VIDEO_DEVICE.split(":", 1)[1])]
    except Exception as err:
        print("Camera %s will not be found again if it is unplugged: %s"
              % (VIDEO_DEVICE, err), file=sys.stderr)
    # Modes, name and image controls through AVFoundation and CoreMediaIO,
    # under the names controls.py uses for v4l2-ctl's.
    try:
        _camera_spec = _importlib_util.spec_from_file_location(
            "webcam_darwin_camera", "{darwin_camera_path}")
        darwin_camera = _importlib_util.module_from_spec(_camera_spec)
        _camera_spec.loader.exec_module(darwin_camera)
        # Pinned to this stream's camera: unplugged, its index is another
        # camera, and status must not show that one's name and modes.
        controls.BACKENDS["avfoundation:"] = darwin_camera.Backend(
            darwin_webcam.unique_ids, pinned=CAMERA_UNIQUE_ID)
    except Exception as err:
        print("Camera %s has no modes or controls here: %s" % (VIDEO_DEVICE, err),
              file=sys.stderr)
    # This stream asks for camera access itself (ask_camera_access); OpenCV's
    # own request blocks, and cannot be answered off the main thread.
    os.environ["OPENCV_AVFOUNDATION_SKIP_AUTH"] = "1"

# macOS: whether this process may use the camera. None on Linux, where
# nothing asks. "waiting" while the person at the Mac has not answered.
CAMERA_ACCESS_STATES = {{0: "waiting", 1: "restricted", 2: "denied", 3: "granted"}}
camera_access = None

def camera_access_status():
    """AVFoundation's answer for this process now, as CAMERA_ACCESS_STATES names it."""
    import AVFoundation
    status = AVFoundation.AVCaptureDevice.authorizationStatusForMediaType_(
        AVFoundation.AVMediaTypeVideo)
    return CAMERA_ACCESS_STATES.get(int(status), "unknown")

def ask_camera_access():
    """Note this process's camera access, and ask for it if never asked.

    macOS shows its dialog once; the answer comes back on another thread.
    A Linux stream, or a Mac without pyobjc, asks nothing.
    """
    global camera_access
    if not VIDEO_DEVICE.startswith("avfoundation:"):
        return
    try:
        import AVFoundation
        camera_access = camera_access_status()
    except Exception:
        return
    if camera_access != "waiting":
        return

    def answered(granted):
        global camera_access
        camera_access = "granted" if granted else "denied"
    AVFoundation.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
        AVFoundation.AVMediaTypeVideo, answered)

def camera_access_problem():
    """Why the camera may not be opened now, or None. Re-read each time, so
    access given in System Settings while the stream runs is used at once."""
    global camera_access
    if camera_access is None:
        return None
    try:
        camera_access = camera_access_status()
    except Exception:
        return None
    if camera_access == "granted":
        return None
    if camera_access == "waiting":
        return "macOS is asking whether %s may use the camera: answer the dialog on the Mac" % sys.executable
    return ("macOS does not let %s use the camera: allow it under System Settings > "
            "Privacy & Security > Camera" % sys.executable)

ask_camera_access()

def find_camera():
    """Point VIDEO_DEVICE at the camera's node as it is now.

    False when the camera is not on the box. The kernel gives a camera
    that comes back the lowest free number, which is not its old one while
    anything still holds the old node open; a Mac numbers its cameras by
    their place in a list, which changes when one is unplugged.
    """
    global VIDEO_DEVICE
    if CAMERA_UNIQUE_ID is not None:
        try:
            ids = darwin_webcam.unique_ids()
        except Exception:
            return True     # the list cannot be read: open the camera as it is
        if CAMERA_UNIQUE_ID not in ids:
            return False
        node = "avfoundation:%d" % ids.index(CAMERA_UNIQUE_ID)
        found = CAMERA_UNIQUE_ID
    elif CAMERA_ADDRESS is not None:
        try:
            node = video_id.resolve_video_device(CAMERA_ADDRESS, VIDEO_DEVICE)
        except video_id.VideoDeviceNotFound:
            return False
        found = CAMERA_ADDRESS
    else:
        return True
    if os.path.realpath(node) != os.path.realpath(VIDEO_DEVICE):
        print("Camera %s is now %s (was %s)" % (found, node, VIDEO_DEVICE),
              file=sys.stderr)
        VIDEO_DEVICE = node
    return True

# The view: pan, rotation and flips as controls.merge_view keeps them, the
# zoom, and render_gen. One reentrant lock guards all three, so no reader
# pairs the zoom of one change with the view of another. zoom_lock is the
# same lock, under the name the zoom functions use.
view_lock = threading.RLock()
current_view = dict(controls.VIEW_DEFAULTS)

# The capture size and rate. A change is handed to the capture thread in
# requested_mode, because only that thread may reopen the device; it falls
# back to the old mode, and says why in mode_error, if the camera refuses.
mode_lock = threading.Lock()
current_mode = dict(controls.DEFAULT_MODE)
requested_mode = None
mode_error = None

zoom_lock = view_lock
current_zoom = 1.0

# Counts the changes to what a frame shows: the zoom, the view, the mode.
# Each published frame carries the count it was made under, so a snapshot
# can wait for a frame that shows the change it follows.
render_gen = 0
# Held while a request reads the view, works out the new one and writes it,
# so two changes at once cannot start from the same view.
view_update_lock = threading.Lock()

# Thread-safe FPS tracking
fps_lock = threading.Lock()
current_fps = 0.0
frame_count = 0
fps_start_time = None

# Single-producer / multi-consumer frame buffer. The capture thread (started
# lazily by the first viewer) is the sole owner of the V4L2 device; every
# /stream handler reads from this shared buffer and writes to its client.
# Without this, V4L2's exclusive-open semantics limit us to one viewer at a
# time and the second connection gets blank frames.
frame_lock = threading.Lock()
frame_condition = threading.Condition(frame_lock)
latest_jpeg = None
# The newest frame as the camera delivered it, before rotation and zoom,
# for /snapshot?raw=1. Encoded only when asked for.
latest_raw = None
# The same frame as the stream shows it, for /record.
latest_frame = None
frame_seq = 0
# render_gen as it was when the newest frame was made, and the render_state()
# its JPEG was made with.
latest_gen = 0
latest_state = None
# Size of the newest frame and when it arrived, for /api/info. Under frame_lock.
frame_width = None
frame_height = None
last_frame_at = None
# Size of the newest frame as the camera delivered it, before any rotation.
raw_width = None
raw_height = None
capture_started = False
capture_started_lock = threading.Lock()

# Requests for one frame in another mode, from /snapshot handlers to the
# capture thread, the only owner of the device (see full_res_still).
still_jobs = queue.Queue()
# Frames read and dropped after the camera opens for a still, while its auto
# exposure and white balance settle, and the longest that may take.
STILL_SETTLE_FRAMES = 6
STILL_SETTLE_SECONDS = 1.5
# How long a handler waits for its still. One takes the capture thread 2 to
# 4 s; the rest covers a still already under way.
STILL_TIMEOUT = 20.0

def load_zoom():
    """Load zoom level from the net's settings."""
    global current_zoom
    zoom = load_entry().get("zoom")
    if isinstance(zoom, (int, float)):
        with zoom_lock:
            current_zoom = max(controls.ZOOM_MIN, min(controls.ZOOM_MAX, float(zoom)))

def bump_gen():
    """Note that the next frame will not look like the last (see render_gen)."""
    global render_gen
    with view_lock:
        render_gen += 1

def get_gen():
    with view_lock:
        return render_gen

def save_zoom(zoom_level):
    """Save zoom level to the net's settings."""
    global current_zoom
    zoom_level = max(controls.ZOOM_MIN, min(controls.ZOOM_MAX, zoom_level))
    if not save_fields(zoom=zoom_level):
        return False
    with zoom_lock:
        current_zoom = zoom_level
    bump_gen()
    return True

def get_zoom():
    """Get current zoom level (thread-safe)."""
    with zoom_lock:
        return current_zoom

def describe_one(logical):
    """The camera's own value and range for one control, or None."""
    return controls.describe_controls(VIDEO_DEVICE).get(logical)

def get_focus():
    """Focus as the camera has it: mode "auto" / "manual" (None when the
    camera has no autofocus), the distance and its range."""
    focus = describe_one("focus")
    if focus is None:
        return dict(mode=None, value=None)
    auto = focus.get("auto")
    return dict(mode=None if auto is None else ("auto" if auto else "manual"),
                value=focus.get("value"), min=focus.get("min"),
                max=focus.get("max"), step=focus.get("step"))

def set_focus(mode, value=None):
    """Switch focus to auto, or to manual at ``value`` (kept if None)."""
    wanted = dict(focus_auto=mode == "auto")
    if mode != "auto" and value is not None:
        wanted["focus"] = value
    taken = controls.apply_controls(VIDEO_DEVICE, wanted)
    ok = bool(taken) and all(taken.values())
    if ok:
        save_controls(wanted)
    return ok

def get_brightness():
    """Brightness as the camera has it, with its range, or value None."""
    brightness = describe_one("brightness")
    if brightness is None:
        return dict(value=None)
    return dict((k, brightness.get(k)) for k in ("value", "min", "max", "step"))

def update_fps():
    """Update FPS calculation (call this for each frame)."""
    global current_fps, frame_count, fps_start_time

    with fps_lock:
        frame_count += 1
        current_time = time.time()

        if fps_start_time is None:
            fps_start_time = current_time

        elapsed = current_time - fps_start_time

        # Update FPS every 30 frames
        if frame_count >= 30:
            current_fps = frame_count / elapsed
            frame_count = 0
            fps_start_time = current_time

def get_fps():
    """Get current FPS (thread-safe).

    0 when no frame came for FPS_STALE_S: the rate is only worked out every
    30 frames, so without this a camera that stopped would keep its last one.
    """
    with fps_lock:
        fps = current_fps
    with frame_lock:
        last = last_frame_at
    if last is None or time.time() - last > FPS_STALE_S:
        return 0.0
    return fps

def restart_fps_count():
    """Start the frame count again, keeping the rate measured so far.

    For after the capture stopped on purpose: counted in, the gap would
    report a healthy camera as a slow one.
    """
    global frame_count, fps_start_time
    with fps_lock:
        frame_count = 0
        fps_start_time = None

def camera_model():
    """The camera's name as the kernel reports it, or None."""
    name = controls.camera_name(VIDEO_DEVICE)
    if name:
        return name
    try:
        # Resolved first, so a /dev/v4l/by-id/... link names its videoN.
        node = os.path.realpath(VIDEO_DEVICE).rsplit("/", 1)[-1]
        with open("/sys/class/video4linux/" + node + "/name", "r") as f:
            return f.read().strip() or None
    except OSError:
        return None

def serve_static(handler, name):
    """Send one of the viewer page's files, or 404.

    Only the names in STATIC_TYPES are served, so nothing in a request path
    reaches the filesystem.
    """
    content_type = STATIC_TYPES.get(name)
    body = None
    if content_type:
        try:
            with open(STATIC_DIR + "/" + name, "rb") as f:
                body = f.read()
        except OSError:
            body = None
    if body is None:
        handler.send_response(404)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    handler.send_response(200)
    handler.send_header("Content-type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    # A box update replaces these files; never let a browser keep the old page.
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)

def _read_json(path):
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict()
    return data if isinstance(data, dict) else dict()

# Settings a stream started by an older box kept in its stream record.
SETTINGS_KEYS = ("controls", "mode", "view", "zoom")

def load_entry():
    """This net's settings, or an empty dict.

    Read from the settings file, falling back key by key to this stream's
    record, where an older box kept them.
    """
    entry = _read_json(SETTINGS_FILE).get(CURRENT_NET)
    entry = dict(entry) if isinstance(entry, dict) else dict()
    legacy = _read_json(STATE_FILE).get(CURRENT_NET)
    if isinstance(legacy, dict):
        for key in SETTINGS_KEYS:
            if key not in entry and key in legacy:
                entry[key] = legacy[key]
    return entry

# One request thread at a time reads, changes and rewrites the settings file.
settings_lock = threading.Lock()

def save_fields(**fields):
    """Write fields into this net's settings. False if it could not."""
    try:
        with settings_lock:
            settings = _read_json(SETTINGS_FILE)
            entry = settings.get(CURRENT_NET)
            entry = dict(entry) if isinstance(entry, dict) else dict()
            entry.update(fields)
            settings[CURRENT_NET] = entry
            # Named for this process: the box service writes the same file
            # through a ".tmp" of its own.
            tmp = "%s.%d.tmp" % (SETTINGS_FILE, os.getpid())
            with open(tmp, "w") as f:
                json.dump(settings, f, indent=2)
            os.replace(tmp, SETTINGS_FILE)
        return True
    except Exception as e:
        print("Error saving settings: %s" % e, file=sys.stderr)
        return False

def load_view_and_mode():
    global current_view, current_mode
    entry = load_entry()
    saved_view = entry.get("view")
    with view_lock:
        current_view = controls.merge_view(None, saved_view if isinstance(saved_view, dict) else dict())
    saved_mode = entry.get("mode")
    if isinstance(saved_mode, dict):
        try:
            mode = dict(width=int(saved_mode["width"]), height=int(saved_mode["height"]),
                        fps=saved_mode["fps"])
        except (KeyError, TypeError, ValueError):
            return
        with mode_lock:
            current_mode = mode

def get_view():
    """The view, its pan pulled inside the picture at the current zoom."""
    with view_lock:
        view = dict(current_view)
    view["pan_x"], view["pan_y"] = controls.clamp_pan(get_zoom(), view["pan_x"], view["pan_y"])
    return view

def set_view(update):
    global current_view
    with view_lock:
        merged = controls.merge_view(current_view, update)
        # A turn or a flip takes the pan with it, to keep the same part of
        # the scene in view.
        current_view = controls.reorient_pan(current_view, merged)
        view = dict(current_view)
    save_fields(view=view)
    bump_gen()
    return get_view()

def apply_view(zoom, view):
    """Set the zoom and the view together. False if they could not be saved."""
    global current_zoom, current_view
    if not save_fields(zoom=zoom, view=view):
        return False
    with view_lock:
        current_view = dict(view)
        current_zoom = zoom
        bump_gen()
    return True

def render_state():
    """(zoom, view) as one pair, as a frame is made with them."""
    with view_lock:
        return current_zoom, dict(current_view)

def view_state():
    """The zoom, the view and the picture's size, as /api/view reports them.

    The size comes from the camera's frame and the rotation as it is now.
    For a moment after a quarter turn, the newest frame is still the old
    way round.
    """
    state = controls.describe_view(*render_state())
    with frame_lock:
        width, height, seq = raw_width, raw_height, frame_seq
        if width is None:
            width, height = frame_width, frame_height
        elif state["rotate"] in (90, 270):
            width, height = height, width
    state.update(width=width, height=height, seq=seq)
    return state

def get_mode():
    with mode_lock:
        return dict(current_mode), mode_error

def request_mode(mode):
    """Ask for a new capture mode; the capture thread switches to it."""
    global requested_mode, current_mode, mode_error
    with capture_started_lock:
        running = capture_started
    with mode_lock:
        mode_error = None
        if running:
            requested_mode = dict(mode)
        else:
            # Nothing is capturing yet: the first viewer opens it in this mode.
            current_mode = dict(mode)
    bump_gen()
    if not running:
        save_fields(mode=mode)

def apply_saved_controls():
    """Put back the camera controls the user set for this net.

    Only those: a control nobody set through lager is left as the camera
    has it, so settings made some other way survive a stream start.
    """
    saved = load_entry().get("controls")
    if isinstance(saved, dict) and saved:
        controls.apply_controls(VIDEO_DEVICE, saved)

def save_controls(values):
    # Keep what the camera holds (a clamped number), not what was asked for.
    values = controls.as_saved(controls.read_controls(VIDEO_DEVICE), values)
    saved = load_entry().get("controls")
    saved = dict(saved) if isinstance(saved, dict) else dict()
    saved.update(values)
    save_fields(controls=saved)

def startup():
    """Load this net's settings and put its saved controls on the camera."""
    load_zoom()
    load_view_and_mode()
    apply_saved_controls()

startup()

def transform(frame, state):
    """Rotate and mirror the frame, then crop it to the zoom and pan of
    ``state``, a render_state()."""
    zoom, view = state
    if view["rotate"] or view["flip_h"] or view["flip_v"]:
        frame = controls.orient(frame, view["rotate"], view["flip_h"], view["flip_v"], cv2=cv2)
    if zoom > 1.0:
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = controls.crop_box(width, height, zoom, view["pan_x"], view["pan_y"])
        # Back to the full size, so zooming does not shrink the picture.
        frame = cv2.resize(frame[y1:y2, x1:x2], (width, height), interpolation=cv2.INTER_LINEAR)
    return frame

def open_camera(mode):
    """The device opened in ``mode``, or None."""
    problem = camera_access_problem()
    if problem:
        print("ERROR: " + problem, file=sys.stderr)
        return None
    if VIDEO_DEVICE.startswith("avfoundation:"):
        # macOS: the camera's index among AVFoundation's video devices.
        cap = cv2.VideoCapture(int(VIDEO_DEVICE.split(":", 1)[1]), cv2.CAP_AVFOUNDATION)
    else:
        cap = cv2.VideoCapture(VIDEO_DEVICE)
    if not cap.isOpened():
        return None
    # Force MJPEG so two cameras can share a USB 2.0 bus. Default cv2
    # negotiation picks YUYV (uncompressed, ~150 Mbps at 640x480 30fps),
    # which doesn't leave room for a second camera on the same bus —
    # the kernel rejects VIDIOC_STREAMON with "Not enough bandwidth for
    # altsetting". MJPEG is roughly 5x smaller and fits two cameras
    # comfortably. Must be set before width/height/fps for negotiation
    # to honor it.
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, mode["width"])
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, mode["height"])
    cap.set(cv2.CAP_PROP_FPS, mode["fps"])
    return cap

def first_frame(cap, seconds=3.0):
    """The first frame a newly opened camera delivers, or None in time."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        ret, frame = cap.read()
        if ret:
            return frame
        time.sleep(0.05)
    return None

def describe_mode(mode):
    return "%dx%d at %s fps" % (mode["width"], mode["height"], mode["fps"])

def switch_mode(cap, old, new):
    """Reopen the camera in ``new``; on failure, back in ``old``.

    Returns (cap, mode in use). A camera that cannot stream the new mode --
    too little USB bandwidth, or it quietly picks another size -- keeps the
    old one, and mode_error says what happened.
    """
    global current_mode, mode_error
    cap.release()
    trial = open_camera(new)
    frame = first_frame(trial) if trial is not None else None
    if frame is not None and tuple(frame.shape[:2]) == (new["height"], new["width"]):
        with mode_lock:
            current_mode = dict(new)
            mode_error = None
        save_fields(mode=new)
        apply_saved_controls()
        return trial, new
    if trial is not None:
        trial.release()
    with mode_lock:
        mode_error = "The camera would not stream %s, so it stays at %s." % (
            describe_mode(new), describe_mode(old))
    cap = open_camera(old)
    apply_saved_controls()
    return cap, old

def settled_frame(cap):
    """A frame from a newly opened camera once its picture has settled, or None."""
    frame = first_frame(cap)
    deadline = time.time() + STILL_SETTLE_SECONDS
    count = 0
    while frame is not None and count < STILL_SETTLE_FRAMES and time.time() < deadline:
        ret, newer = cap.read()
        if ret:
            frame = newer
            count += 1
        else:
            time.sleep(0.02)
    return frame

def reopen_camera(mode, tries=3):
    """The device opened in ``mode`` and delivering frames, or None.

    Tried again when the device is not free yet, or opens and sends nothing.
    """
    for _attempt in range(tries):
        cap = open_camera(mode)
        if cap is not None:
            if first_frame(cap, 2.0) is not None:
                return cap
            cap.release()
        time.sleep(0.3)
    return None

def take_still(cap, mode, still_mode):
    """One frame in ``still_mode``, with the stream put back in ``mode``.

    Returns (cap, frame, error, when the frame was read). Only the capture
    thread may call it: the device is closed and opened twice, and the
    stream has no new frame for as long as that takes.
    """
    cap.release()
    frame = None
    trial = open_camera(still_mode)
    if trial is not None:
        apply_saved_controls()
        frame = settled_frame(trial)
        trial.release()
    taken = time.time()
    error = None
    if frame is None or tuple(frame.shape[:2]) != (still_mode["height"], still_mode["width"]):
        frame = None
        error = "The camera would not deliver a still at %s." % describe_mode(still_mode)
    cap = reopen_camera(mode)
    apply_saved_controls()
    return cap, frame, error, taken

class StillFailed(Exception):
    """No full-resolution still could be taken. The message says why."""

# One recording at a time: each one encodes every frame it writes.
record_lock = threading.Lock()
# What the name of a recording's temporary file starts with: it has the port.
RECORD_FILE_PREFIX = "webcam_record_%d_" % PORT

def remove_stale_recordings():
    """Remove the files of recordings that an earlier streamer on this port
    did not finish. One that is stopped while it records cannot remove its
    own. For the streamer that holds the port: no other one records to
    these names."""
    for stale in glob.glob(os.path.join(tempfile.gettempdir(), RECORD_FILE_PREFIX + "*.mp4")):
        try:
            os.remove(stale)
        except OSError:
            pass

def record(options):
    """(mp4 bytes, description) of a recording of what the stream shows.

    ``options`` is what controls.parse_record_query gives. (None, None) when
    the camera delivers no frame to start with; RuntimeError or OSError,
    with the reason, when the video could not be written. OpenCV writes a
    video only to a file, so it goes to a temporary one that is read back
    and removed.
    """
    # A frame from after the request: the one in the buffer can be old, from
    # a camera that has stopped since.
    found = wait_for_frame(fresh=True)
    if found is None:
        return None, None
    size = controls.video_size(found["width"], found["height"],
                               options["max_size"] or controls.RECORD_SIZE_DEFAULT)
    fps = options["fps"] or controls.default_record_fps(get_mode()[0].get("fps"))

    def newest_frame():
        with frame_lock:
            return latest_frame

    handle, path = tempfile.mkstemp(prefix=RECORD_FILE_PREFIX, suffix=".mp4")
    os.close(handle)
    try:
        described = controls.record_video(path, newest_frame, cv2, options["duration"], fps, size)
        with open(path, "rb") as f:
            return f.read(), described
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

def full_res_still():
    """(frame, when it was read) for one frame in the camera's largest mode.

    The largest of the stream's own aspect ratio, so a position on the still
    is the same place as on the stream. None when the stream already runs in
    that mode, or the camera lists none: the stream's own frame is then the
    largest there is. Raises StillFailed when the camera does not deliver
    the still.
    """
    mode, _error = get_mode()
    best = controls.largest_mode(controls.list_modes(VIDEO_DEVICE), like=mode)
    if best is None or best["width"] * best["height"] <= mode["width"] * mode["height"]:
        return None
    job = dict(mode=best, answer=queue.Queue(maxsize=1), given_up=threading.Event())
    still_jobs.put(job)
    try:
        frame, error, taken = job["answer"].get(timeout=STILL_TIMEOUT)
    except queue.Empty:
        # The capture thread skips a still nobody waits for.
        job["given_up"].set()
        raise StillFailed(
            "The camera delivered no full-resolution still in %d s." % STILL_TIMEOUT) from None
    if error:
        raise StillFailed(error)
    return frame, taken

def waiting_stills():
    """Take every still request off the queue; return those still waited for."""
    jobs = []
    try:
        while True:
            job = still_jobs.get_nowait()
            if not job["given_up"].is_set():
                jobs.append(job)
    except queue.Empty:
        return jobs

def wait_for_frame(fresh=False, timeout=5.0):
    """The newest frame, once it shows the view as it is now.

    Returns a dict (jpeg, raw, seq, at, width, height, state), or None when
    no such frame came within ``timeout``. A frame made before the last
    zoom, pan, turn or mode change does not count, so a snapshot that
    follows one shows it. With ``fresh`` the frame must also be one the
    camera exposed after this call: two frames on, because the next may
    already be on its way. ``state`` is the render_state() the JPEG was made
    with; the view may have changed since.
    """
    want_gen = get_gen()
    deadline = time.time() + timeout
    with frame_condition:
        want_seq = frame_seq + 2 if fresh else 0
        while latest_jpeg is None or latest_gen < want_gen or frame_seq < want_seq:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            frame_condition.wait(timeout=remaining)
        return dict(jpeg=latest_jpeg, raw=latest_raw, seq=frame_seq, at=last_frame_at,
                    width=frame_width, height=frame_height, state=latest_state)

def snapshot(options):
    """(jpeg bytes, description) of the picture a /snapshot request asks for.

    ``options`` is what controls.parse_still_query gives. With only ``fresh``
    or nothing set, the answer is the stream's own JPEG. Any other option
    makes a still from the camera's frame and leaves the stream's view alone.
    (None, None) when no frame came to make it from; StillFailed when a
    full-resolution still was asked for and not delivered.
    """
    still = full_res_still() if options["full_res"] else None
    if still is not None:
        # Taken for this request, so outside the stream's numbering.
        frame, taken = still
        found = dict(raw=frame, seq=None, at=taken)
    else:
        found = wait_for_frame(options["fresh"])
        if found is None:
            return None, None
    if any(options[name] for name in ("full_res", "raw", "region", "max_size", "grid")):
        zoom, view = render_state()
        region = options["region"]
        if region is None and not options["raw"]:
            # No region asked for: what the stream shows, cut from the frame
            # at the camera's own pixels.
            region = controls.view_region(zoom, view["pan_x"], view["pan_y"])
        jpeg, described = controls.render_still(
            found["raw"], cv2, view=None if options["raw"] else view, region=region,
            max_size=options["max_size"], grid=options["grid"])
        if jpeg is None:
            return None, None
    else:
        # The stream's own JPEG, described by the view it was made with:
        # the view can have changed since.
        jpeg = found["jpeg"]
        zoom, view = found["state"]
        size = (found["width"], found["height"])
        described = controls.describe_still(
            *size, controls.view_region(zoom, view["pan_x"], view["pan_y"]), size, zoom)
    described.update(seq=found["seq"], age=round(time.time() - found["at"], 3))
    return jpeg, described

def start_capture():
    """Start the single capture thread that fills the shared frame buffer.

    Idempotent — safe to call from every /stream handler. Only the first
    caller actually starts the thread; subsequent calls are no-ops.
    """
    global capture_started
    with capture_started_lock:
        if capture_started:
            return
        capture_started = True

    def loop():
        global latest_jpeg, latest_raw, frame_seq, frame_width, frame_height, last_frame_at
        global requested_mode, latest_gen, latest_state, raw_width, raw_height
        global capture_started, latest_frame
        cap = None
        try:
            mode, _error = get_mode()
            if not find_camera():
                print("ERROR: Camera %s is not on the box"
                      % (CAMERA_UNIQUE_ID or CAMERA_ADDRESS), file=sys.stderr)
                return
            cap = open_camera(mode)
            if cap is None:
                print("ERROR: Could not open video device %s" % VIDEO_DEVICE, file=sys.stderr)
                return
            apply_saved_controls()
            # When a read last worked, or the camera was (re)opened.
            last_read_ok = time.time()
            while True:
                # Read before anything that decides what this frame shows, so
                # a change made while it is read or encoded leaves it marked
                # as the older view.
                gen = get_gen()
                jobs = waiting_stills()
                if jobs:
                    # One still answers every handler that waits: each asked
                    # for the largest mode, and before the still was taken.
                    answer = (None, "The camera failed while it took the still.", None)
                    try:
                        cap, *answer = take_still(cap, mode, jobs[0]["mode"])
                    finally:
                        for job in jobs:
                            job["answer"].put(tuple(answer))
                    restart_fps_count()
                    # The frame in the buffer is from before the still. A
                    # snapshot asked for from here on waits for a new one.
                    bump_gen()
                    if cap is None:
                        print("ERROR: Could not reopen video device %s" % VIDEO_DEVICE, file=sys.stderr)
                        return
                    last_read_ok = time.time()
                    continue
                with mode_lock:
                    wanted, requested_mode = requested_mode, None
                if wanted and wanted != mode:
                    cap, mode = switch_mode(cap, mode, wanted)
                    if cap is None:
                        print("ERROR: Could not reopen video device %s" % VIDEO_DEVICE, file=sys.stderr)
                        return
                    last_read_ok = time.time()
                    continue
                ret, raw = cap.read()
                if not ret:
                    if time.time() - last_read_ok > READ_FAIL_S:
                        # Gone, not slow: a read waits for the next frame,
                        # and fails at once on a device that has left. The
                        # node is let go below, and the next request for a
                        # frame looks for the camera again.
                        print("ERROR: %s delivered no frame for %.0f s; closing it"
                              % (VIDEO_DEVICE, READ_FAIL_S), file=sys.stderr)
                        return
                    time.sleep(0.05)
                    continue
                last_read_ok = time.time()
                state = render_state()
                frame = transform(raw, state)
                update_fps()
                ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
                if not ok:
                    continue
                with frame_condition:
                    latest_jpeg = jpeg.tobytes()
                    latest_raw = raw
                    latest_frame = frame
                    latest_gen = gen
                    latest_state = state
                    frame_seq += 1
                    frame_height, frame_width = frame.shape[:2]
                    raw_height, raw_width = raw.shape[:2]
                    last_frame_at = time.time()
                    frame_condition.notify_all()
        finally:
            if cap is not None:
                cap.release()
            # The newest frame is from a camera nobody reads any more: a
            # snapshot must not pass it off as the picture now. last_frame_at
            # stays, so /api/info tells how long ago the camera last sent one.
            with frame_condition:
                latest_jpeg = None
                latest_raw = None
                frame_condition.notify_all()
            # get_fps says 0 while no frame comes. The count starts again,
            # so the gap does not go into the rate when the camera is back.
            restart_fps_count()
            # No frame comes without this thread. The next request for one
            # starts another: the camera may be back by then.
            with capture_started_lock:
                capture_started = False
            for job in waiting_stills():
                job["answer"].put((None, "The camera is not delivering frames.", None))

    threading.Thread(target=loop, daemon=True).start()

def send_json(handler, data, status=200):
    body = json.dumps(data).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
    handler.end_headers()
    handler.wfile.write(body)

def read_json(handler):
    """The request's JSON object body, or an empty dict."""
    length = int(handler.headers.get("Content-Length", 0) or 0)
    try:
        data = json.loads(handler.rfile.read(length).decode("utf-8")) if length else dict()
    except (ValueError, UnicodeDecodeError):
        data = dict()
    return data if isinstance(data, dict) else dict()

def read_json_object(handler):
    """The request's JSON object body: an empty dict for no body, None for
    a body that is not a JSON object."""
    length = int(handler.headers.get("Content-Length", 0) or 0)
    if not length:
        return dict()
    try:
        data = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None

def send_text(handler, status, text):
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)

class StreamingHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        """Handle HEAD requests"""
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()

    def do_POST(self):
        """Handle POST requests for zoom control"""
        path_only = self.path.split('?')[0]
        if path_only in ("/api/zoom/in", "/api/zoom/out", "/api/zoom/reset", "/api/focus/auto"):
            # These take no body, but read any that was sent: answering with
            # it unread makes the socket close with a reset, and the browser
            # reports the request failed.
            read_json(self)

        if path_only == "/api/zoom/in":
            # Zoom in by 0.25x
            with view_update_lock:
                success = save_zoom(min(controls.ZOOM_MAX, get_zoom() + 0.25))

            response = {{"success": success, "zoom": get_zoom()}}
            json_response = json.dumps(response)

            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json_response.encode("utf-8"))

        elif path_only == "/api/zoom/out":
            # Zoom out by 0.25x
            with view_update_lock:
                success = save_zoom(max(controls.ZOOM_MIN, get_zoom() - 0.25))

            response = {{"success": success, "zoom": get_zoom()}}
            json_response = json.dumps(response)

            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json_response.encode("utf-8"))

        elif path_only == "/api/zoom/reset":
            # Reset zoom to 1.0, and the pan to the middle for the next zoom.
            with view_update_lock:
                success = save_zoom(controls.ZOOM_MIN)
                set_view(dict(pan_x=0.5, pan_y=0.5))

            response = {{"success": success, "zoom": get_zoom()}}
            json_response = json.dumps(response)

            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json_response.encode("utf-8"))

        elif path_only == "/api/zoom/set":
            # Set zoom to an explicit value
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{{}}"

            try:
                data = json.loads(body)
                target_zoom = float(data.get("zoom", get_zoom()))
            except Exception:
                target_zoom = get_zoom()
            if target_zoom != target_zoom:
                # NaN: every comparison with it is false, so the clamp in
                # save_zoom would turn it into the maximum.
                target_zoom = get_zoom()

            with view_update_lock:
                success = save_zoom(target_zoom)

            response = {{"success": success, "zoom": get_zoom()}}
            json_response = json.dumps(response)

            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json_response.encode("utf-8"))

        elif path_only == "/api/focus/auto":
            success = set_focus("auto")
            send_json(self, dict(get_focus(), success=success))

        elif path_only == "/api/focus/manual":
            # {{"value": N}} in the camera's own range; without a value the
            # current distance is kept.
            data = read_json(self)
            try:
                value = int(data["value"]) if "value" in data else None
            except (TypeError, ValueError):
                send_json(self, dict(get_focus(), success=False, error="value must be a number"), 400)
                return
            success = set_focus("manual", value)
            send_json(self, dict(get_focus(), success=success))

        elif path_only == "/api/brightness/set":
            data = read_json(self)
            success = "value" in data and controls.set_control(VIDEO_DEVICE, "brightness", data["value"])
            if success:
                save_controls(dict(brightness=data["value"]))
            send_json(self, dict(get_brightness(), success=bool(success)))

        elif path_only == "/api/pan/set":
            # The centre of the zoomed region, as fractions of the picture.
            data = read_json(self)
            update = dict()
            for key, field in (("x", "pan_x"), ("y", "pan_y")):
                if key in data:
                    update[field] = data[key]
            with view_update_lock:
                view = set_view(update)
            send_json(self, dict(success=True, view=view))

        elif path_only == "/api/orientation/set":
            # Any of rotate (0, 90, 180, 270), flip_h, flip_v.
            data = read_json(self)
            update = dict((k, data[k]) for k in ("rotate", "flip_h", "flip_v") if k in data)
            with view_update_lock:
                view = set_view(update)
            send_json(self, dict(success=True, view=view))

        elif path_only == "/api/view/set":
            # Zoom, pan and orientation in one checked step, for a script or
            # an assistant. controls.plan_view has the fields. A value that
            # cannot be applied is a 400 that says why; one that had to be
            # pulled into range is named in "clamped".
            data = read_json_object(self)
            try:
                if data is None:
                    raise ValueError("the body must be a JSON object")
                with view_update_lock:
                    zoom, view, clamped = controls.plan_view(*render_state(), data)
                    saved = apply_view(zoom, view)
                    state = view_state()
            except ValueError as err:
                send_json(self, dict(success=False, error=str(err)), 400)
                return
            if not saved:
                send_json(self, dict(success=False, error="The view could not be saved."), 500)
                return
            send_json(self, dict(state, success=True, clamped=clamped))

        elif path_only == "/api/mode/set":
            data = read_json(self)
            try:
                mode = dict(width=int(data["width"]), height=int(data["height"]),
                            fps=data["fps"] if isinstance(data["fps"], (int, float)) else float(data["fps"]))
            except (KeyError, TypeError, ValueError):
                send_json(self, dict(success=False, error="width, height and fps are required"), 400)
                return
            if isinstance(mode["fps"], float) and mode["fps"].is_integer():
                mode["fps"] = int(mode["fps"])
            if not controls.valid_mode(controls.list_modes(VIDEO_DEVICE),
                                       mode["width"], mode["height"], mode["fps"]):
                send_json(self, dict(success=False,
                                     error="The camera does not offer %s." % describe_mode(mode)), 400)
                return
            request_mode(mode)
            send_json(self, dict(success=True, requested=mode))

        elif path_only == "/api/controls/set":
            # {{"control": <a name in controls.CONTROL_NAMES>, "value": ...}};
            # the auto switches take a bool.
            data = read_json(self)
            key = data.get("control")
            if key not in controls.CONTROL_NAMES or "value" not in data:
                send_json(self, dict(success=False, error="unknown control"), 400)
                return
            value = bool(data["value"]) if key in controls.SWITCHES else data["value"]
            success = controls.set_control(VIDEO_DEVICE, key, value)
            if success:
                save_controls({{key: value}})
            send_json(self, dict(success=success, controls=controls.describe_controls(VIDEO_DEVICE)))

        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        # Handle query parameters by checking path without query string
        path_only = self.path.split('?')[0]

        if path_only == "/api/zoom":
            # Return current zoom level
            try:
                response_data = {{"zoom": get_zoom()}}
                json_response = json.dumps(response_data)

                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(json_response.encode("utf-8"))
            except Exception as e:
                error_response = '{{"error":"' + str(e) + '"}}'
                self.send_response(500)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(error_response.encode("utf-8"))

        elif path_only == "/api/fps":
            # Return current FPS
            try:
                response_data = {{"fps": round(get_fps(), 1)}}
                json_response = json.dumps(response_data)

                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(json_response.encode("utf-8"))
            except Exception as e:
                error_response = '{{"error":"' + str(e) + '"}}'
                self.send_response(500)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                self.wfile.write(error_response.encode("utf-8"))

        elif path_only == "/api/focus":
            send_json(self, get_focus())

        elif path_only == "/api/brightness":
            send_json(self, get_brightness())

        elif path_only == "/api/streams":
            # Return list of active streams as JSON
            try:
                streams_list = []

                # Try to read state file
                try:
                    with open(STATE_FILE, "r") as f:
                        state = json.load(f)
                        for name, info in state.items():
                            streams_list.append({{
                                "name": name,
                                "port": info.get("port", 8081)
                            }})
                        streams_list.sort(key=lambda x: x["name"])
                except (FileNotFoundError, json.JSONDecodeError, OSError):
                    pass  # Empty list if file doesn't exist or can't be read

                response_data = {{
                    "streams": streams_list,
                    "current": CURRENT_NET,
                    "box_ip": BOX_IP
                }}

                json_response = json.dumps(response_data)

                self.send_response(200)
                self.send_header("Content-type", "application/json")
                self.send_header("Content-Length", str(len(json_response)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.end_headers()
                self.wfile.write(json_response.encode("utf-8"))
            except Exception as e:
                # Fallback error response
                error_response = '{{"streams":[],"current":"","box_ip":"","error":"' + str(e) + '"}}'
                self.send_response(500)
                self.send_header("Content-type", "application/json")
                self.send_header("Content-Length", str(len(error_response)))
                self.end_headers()
                self.wfile.write(error_response.encode("utf-8"))

        elif path_only == "/snapshot" or path_only.startswith("/snapshot/"):
            # One JPEG frame from the shared buffer. Scripts and assistants
            # that only need to *look* at the bench grab this instead of
            # parsing the multipart /stream; it shares the capture thread
            # with the live viewers, so it never contends for the device.
            # ?raw=1 is the frame as the camera delivered it, before the
            # view's rotation, flips and zoom: for a script analysing it.
            # The other options make a still of its own from that frame,
            # and leave the stream's view alone:
            #   region=x1,y1,x2,y2  that part of the picture, as fractions,
            #                       whatever the stream is zoomed to
            #   max_size=N          scaled down to N pixels on the longer side
            #   grid=1              a labeled coordinate grid drawn over it
            #   fresh=1             a frame exposed after this request
            #   full_res=1          one frame in the camera's largest mode;
            #                       the stream stops for the seconds that takes
            # X-Lager-Frame describes the answer as JSON: its size, the
            # region it shows, the frame's number and age.
            try:
                options = controls.parse_still_query(parse_qs(urlsplit(self.path).query))
            except ValueError as err:
                send_text(self, 400, str(err))
                return
            start_capture()
            try:
                jpeg_bytes, described = snapshot(options)
            except StillFailed as err:
                send_text(self, 503, str(err))
                return
            if jpeg_bytes is None:
                send_text(self, 503, "No frame available")
            else:
                self.send_response(200)
                self.send_header("Content-type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Lager-Frame", json.dumps(described))
                self.end_headers()
                try:
                    self.wfile.write(jpeg_bytes)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        elif path_only == "/record" or path_only.startswith("/record/"):
            # A video of what the stream shows, for ?duration= seconds:
            # MPEG-4 in an .mp4, one frame every 1/fps seconds (?fps=, the
            # stream's rate when not given), no larger than ?max_size= pixels
            # on its longer side. The answer comes when the recording is
            # over. X-Lager-Video describes it as JSON.
            try:
                options = controls.parse_record_query(parse_qs(urlsplit(self.path).query))
            except ValueError as err:
                send_text(self, 400, str(err))
                return
            if not record_lock.acquire(blocking=False):
                send_text(self, 409, "A recording of this stream is already running.")
                return
            try:
                start_capture()
                video, described = record(options)
            except (RuntimeError, OSError) as err:
                send_text(self, 503, str(err))
                return
            finally:
                record_lock.release()
            if video is None:
                send_text(self, 503, "No frame available")
            else:
                self.send_response(200)
                self.send_header("Content-type", "video/mp4")
                self.send_header("Content-Length", str(len(video)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Lager-Video", json.dumps(described))
                self.end_headers()
                try:
                    self.wfile.write(video)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        elif path_only == "/test":
            # Simple test endpoint
            self.send_response(200)
            self.send_header("Content-type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")

        elif path_only == "/" or path_only.startswith("/static/"):
            # The viewer page and its assets, from lager/static/webcam/.
            name = "index.html" if path_only == "/" else path_only[len("/static/"):]
            serve_static(self, name)

        elif path_only == "/api/modes":
            mode, error = get_mode()
            send_json(self, dict(modes=controls.list_modes(VIDEO_DEVICE), current=mode, error=error))

        elif path_only == "/api/controls":
            send_json(self, controls.describe_controls(VIDEO_DEVICE))

        elif path_only == "/api/view":
            send_json(self, view_state())

        elif path_only == "/api/info":
            # Everything the viewer page shows about this stream, in one poll.
            entry = {{}}
            try:
                with open(STATE_FILE, "r") as f:
                    entry = json.load(f).get(CURRENT_NET) or {{}}
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                pass
            with frame_lock:
                width, height, last = frame_width, frame_height, last_frame_at
            with capture_started_lock:
                capturing = capture_started
            response_data = {{
                "net": CURRENT_NET,
                "video_device": VIDEO_DEVICE,
                "model": camera_model(),
                "port": PORT,
                "source": entry.get("source"),
                "started_by": entry.get("started_by"),
                "fps": round(get_fps(), 1),
                "zoom": get_zoom(),
                "width": width,
                "height": height,
                # Seconds since the newest frame, or None before the first.
                # The page calls a stream stalled when this grows, since the
                # fps figure only updates every 30 frames and freezes with it.
                "frame_age": None if last is None else round(time.time() - last, 2),
                # Whether the camera is open. It opens on the first request
                # for a frame, so no frame yet means either that nobody has
                # asked (False) or that the camera sends nothing (True).
                "capturing": capturing,
                # macOS only: whether this process may use the camera.
                "camera_access": camera_access,
                "view": get_view(),
                "mode": get_mode()[0],
                "mode_error": get_mode()[1],
            }}
            body = json.dumps(response_data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(body)

        elif path_only == "/stream" or path_only.startswith("/stream/"):
            # Read from the shared frame buffer instead of opening cv2 here,
            # so multiple viewers can watch the same stream concurrently.
            # The capture thread is the only owner of /dev/videoN.
            start_capture()

            self.send_response(200)
            self.send_header("Content-type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()

            last_seq = 0
            try:
                while True:
                    with frame_condition:
                        while frame_seq == last_seq:
                            # 5s timeout protects against a stalled capture
                            # thread holding viewers indefinitely.
                            if not frame_condition.wait(timeout=5.0):
                                # No frame for 5 s. If the capture thread
                                # ended (its camera went away), start
                                # another: the camera may be back.
                                start_capture()
                        jpeg_bytes = latest_jpeg
                        last_seq = frame_seq
                    if jpeg_bytes is None:
                        continue
                    self.wfile.write(b"--frame\\r\\n")
                    self.wfile.write(b"Content-Type: image/jpeg\\r\\n\\r\\n")
                    self.wfile.write(jpeg_bytes)
                    self.wfile.write(b"\\r\\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # Suppress logs

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle requests in separate threads."""
    daemon_threads = True
    allow_reuse_address = True
    # The default backlog of 5 resets connections when a script asks for
    # several stills at once while viewer pages poll.
    request_queue_size = 32

server = ThreadedHTTPServer(("{bind}", {port}), StreamingHandler)
remove_stale_recordings()
print("Webcam server started on port {port}", file=sys.stderr)

def main_run_loop():
    """A Cocoa run loop for the main thread, or None where there is none.

    macOS changes a process's list of cameras, which OpenCV opens an index
    of, only through its main run loop. Without one the list stays as it was
    when the stream started: a camera that is unplugged looks attached, and
    once plugged back in it is never found. Measured on a Mac with a BRIO.
    """
    if not VIDEO_DEVICE.startswith("avfoundation:"):
        return None
    try:
        from Foundation import NSDate, NSRunLoop
    except ImportError:
        return None
    return lambda: NSRunLoop.currentRunLoop().runUntilDate_(
        NSDate.dateWithTimeIntervalSinceNow_(1.0))

spin = main_run_loop()
if spin is None:
    server.serve_forever()
else:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while True:
        spin()
'''

        # Write script to a temporary file
        script_path = f"/tmp/webcam_stream_{port}.py"
        with open(script_path, "w") as f:
            f.write(script)

        # Make script executable
        os.chmod(script_path, 0o755)

        # Start the process in background using nohup to truly detach
        # Redirect output to log file for debugging
        log_path = f"/tmp/webcam_stream_{port}.log"

        # Use shell=True with nohup to ensure process persists
        cmd = (f"nohup {shlex.quote(STREAM_PYTHON)} {script_path} > {log_path} 2>&1 "
               f"& echo $!")
        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True
        )

        if result.returncode != 0:
            raise RuntimeError(f"Failed to start webcam stream: {result.stderr}")

        # Get the PID from the echo output
        try:
            pid = int(result.stdout.strip())
        except ValueError:
            # Fallback: try to find the process
            time.sleep(0.5)
            find_result = subprocess.run(
                ["pgrep", "-f", script_path],
                capture_output=True,
                text=True
            )
            if find_result.returncode == 0 and find_result.stdout.strip():
                pid = int(find_result.stdout.strip().split()[0])
            else:
                raise RuntimeError(f"Failed to get PID of webcam stream process")

        return pid

    def _is_process_alive(self, pid: int, port: Optional[int] = None) -> bool:
        """True while ``pid`` runs and, given ``port``, is that port's stream.

        A pid alone is not enough: the state file survives a container
        restart (it is in /etc/lager) and pids start over, so a saved pid can
        name any process in the new container. Each stream runs
        /tmp/webcam_stream_<port>.py, so its command line says which it is.
        Where /proc cannot be read, existence is all there is to go on.
        """
        try:
            os.kill(pid, 0)  # Signal 0 checks if process exists
        except ProcessLookupError:
            return False
        except PermissionError:
            return False  # someone else's process, so not a stream we started
        if port is None:
            return True
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return True
        return f"webcam_stream_{port}.py" in cmdline

    def cleanup_dead_streams(self):
        """Clean up state for streams whose processes have died."""
        state = self.state.load()
        dead_streams = []

        for net_name, info in state.items():
            if not self._is_process_alive(info["pid"], info.get("port")):
                dead_streams.append(net_name)

        for net_name in dead_streams:
            self.state.remove_stream(net_name)

    def get_active_streams(self) -> List[str]:
        """
        Get list of active stream names.

        Returns:
            List of stream names currently running
        """
        self.cleanup_dead_streams()
        return list(self.state.get_all_streams().keys())


# Convenience functions for use in CLI implementation scripts

def start_stream(net_name: str, video_device: str, box_ip: str,
                 source: Optional[str] = None, started_by: Optional[str] = None) -> Dict:
    """Start a webcam stream."""
    service = WebcamService()
    service.cleanup_dead_streams()
    return service.start_stream(net_name, video_device, box_ip,
                                source=source, started_by=started_by)


def stop_stream(net_name: str) -> bool:
    """Stop a webcam stream."""
    service = WebcamService()
    return service.stop_stream(net_name)


def get_stream_info(net_name: str, box_ip: str) -> Optional[Dict]:
    """Get stream info including URL."""
    service = WebcamService()
    service.cleanup_dead_streams()

    url = service.get_stream_url(net_name, box_ip)
    if not url:
        return None

    stream_data = service.state.get_stream(net_name)
    return {
        "url": url,
        "port": stream_data["port"],
        "video_device": stream_data["video_device"],
        "source": stream_data.get("source"),
        "started_by": stream_data.get("started_by"),
    }


def get_active_streams() -> List[str]:
    """Get list of active stream names."""
    service = WebcamService()
    service.cleanup_dead_streams()
    return list(service.state.get_all_streams().keys())


def rename_stream(old_name: str, new_name: str) -> bool:
    """
    Rename a webcam stream.

    Args:
        old_name: Current stream name
        new_name: New stream name

    Returns:
        True if renamed successfully, False if stream not found
    """
    state = WebcamStreamState()
    return state.rename_stream(old_name, new_name)
