# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the webcam net's frame, view and control methods
(box/lager/automation/webcam/webcam_net_wrapper.py).

``snapshot``, ``frame``, ``view`` and ``set_view`` talk to the running
stream's own server over 127.0.0.1, here a stand-in. The control methods run
v4l2-ctl through ``controls.py``; each test loads a fresh copy of that module
under a fake v4l2-ctl and puts it in the wrapper's place. Settings go to a
temp state directory, never /etc/lager.
"""

import importlib.util
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from lager.automation.webcam import service as svc_mod
from lager.automation.webcam import webcam_net_wrapper as wrapper_mod

_CONTROLS = Path(wrapper_mod.__file__).with_name('controls.py')

# A global-shutter camera with every auto mode on, as one comes out of the box.
CTRLS = """
                     brightness 0x00980900 (int)    : min=-64 max=64 step=1 default=0 value=10 flags=0x00001000
                          gamma 0x00980910 (int)    : min=64 max=300 step=1 default=110 value=110 flags=0x00001000
        white_balance_automatic 0x0098090c (bool)   : default=1 value=1
      white_balance_temperature 0x0098091a (int)    : min=2800 max=6500 step=1 default=4600 value=5100 flags=0x00001000
           power_line_frequency 0x00980918 (menu)   : min=0 max=2 default=1 value=1 (50 Hz)
                0: Disabled
                1: 50 Hz
                2: 60 Hz
                  auto_exposure 0x009a0901 (menu)   : min=0 max=3 default=3 value=3 (Aperture Priority Mode)
                1: Manual Mode
                3: Aperture Priority Mode
         exposure_time_absolute 0x009a0902 (int)    : min=1 max=10000 step=1 default=156 value=156 flags=0x00001000
                 focus_absolute 0x009a090a (int)    : min=0 max=1023 step=1 default=0 value=383 flags=0x00001000
     focus_automatic_continuous 0x009a090c (bool)   : default=1 value=1
"""


class Camera:
    """v4l2-ctl over a camera that keeps what it is sent, as a real one does."""

    def __init__(self, text=CTRLS):
        self.values = {}
        self.text = text
        self.sets = []

    def listing(self):
        out = []
        for line in self.text.splitlines():
            name = line.split()[0] if line.split() else ''
            if name in self.values:
                head, _sep, tail = line.partition(' value=')
                rest = tail.split(' ', 1)
                line = f"{head} value={self.values[name]}" + (' ' + rest[1] if len(rest) > 1 else '')
            out.append(line)
        return '\n'.join(out)

    def __call__(self, args, **_kwargs):
        if '-c' in args:
            name, value = args[args.index('-c') + 1].split('=')
            self.sets.append(f'{name}={value}')
            self.values[name] = int(value)
            return subprocess.CompletedProcess(args, 0, '', '')
        return subprocess.CompletedProcess(args, 0, self.listing(), '')


@pytest.fixture
def camera():
    return Camera()


@pytest.fixture
def webcam(tmp_path, camera):
    """A webcam net on /dev/video8 whose v4l2-ctl is ``camera``."""
    with patch('subprocess.run', side_effect=camera):
        spec = importlib.util.spec_from_file_location('webcam_controls_for_wrapper', _CONTROLS)
        controls = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(controls)   # binds the fake as its default run
    service = svc_mod.WebcamService.__new__(svc_mod.WebcamService)
    service.state = svc_mod.WebcamStreamState(state_file=tmp_path / 'webcam_streams.json')
    with patch.object(wrapper_mod, '_controls', controls), \
            patch.object(wrapper_mod, 'WebcamService', return_value=service):
        yield wrapper_mod.WebcamNetWrapper('led_cam', {'pin': '/dev/video8'})


def test_video_device_follows_the_address_each_time_it_is_read(webcam):
    webcam._config['address'] = 'usb-port:1-1.4'
    with patch.object(wrapper_mod, 'resolve_video_device',
                      side_effect=['/dev/video2', '/dev/video6']) as resolve:
        assert webcam.video_device == '/dev/video2'
        assert webcam.video_device == '/dev/video6'
    resolve.assert_called_with('usb-port:1-1.4', '/dev/video8')


def test_a_net_with_no_address_keeps_its_saved_device(webcam):
    assert webcam.video_device == '/dev/video8'


def test_getting_a_net_with_its_camera_unplugged_does_not_raise():
    with patch.object(wrapper_mod, 'WebcamService'):
        cam = wrapper_mod.WebcamNetWrapper(
            'led_cam', {'pin': '/dev/video8', 'address': 'usb-port:9-9'})
    assert 'video8' in repr(cam)


def _saved(webcam):
    return webcam._service.state.get_settings('led_cam').get('controls')


# ---------- controls ----------

def test_controls_are_the_cameras_with_their_ranges(webcam):
    described = webcam.controls()
    assert described['brightness']['min'] == -64 and described['brightness']['max'] == 64
    assert described['focus']['auto'] is True
    assert [o['label'] for o in described['power_line_frequency']['options']] == \
        ['Disabled', '50 Hz', '60 Hz']


def test_set_control_writes_and_keeps_it_for_the_net(webcam, camera):
    assert webcam.set_control('focus', 383) is True
    assert webcam.set_control('focus_auto', 0) is True
    assert camera.sets == ['focus_absolute=383', 'focus_automatic_continuous=0']
    assert _saved(webcam) == {'focus': 383, 'focus_auto': False}


def test_a_value_the_camera_refuses_is_not_kept(webcam, camera):
    assert webcam.set_control('power_line_frequency', 7) is False
    assert camera.sets == [] and _saved(webcam) is None
    with pytest.raises(ValueError, match='zoom'):
        webcam.set_control('zoom', 2)


def test_lock_turns_every_auto_off_and_keeps_the_rest(webcam, camera):
    report = webcam.lock_controls(exposure=312, power_line_frequency=2)
    assert report['ok'] is True
    assert camera.sets[:3] == ['auto_exposure=1', 'white_balance_automatic=0',
                               'focus_automatic_continuous=0']
    assert report['controls']['exposure'] == {'wanted': 312, 'actual': 312}
    assert report['controls']['focus'] == {'wanted': 383, 'actual': 383}
    assert report['controls']['white_balance_auto'] == {'wanted': False, 'actual': False}
    # Saved whole, so the next stream start puts every one back.
    assert _saved(webcam) == {
        'exposure_auto': False, 'exposure': 312, 'white_balance_auto': False,
        'white_balance_temperature': 5100, 'focus_auto': False, 'focus': 383,
        'brightness': 10, 'gamma': 110, 'power_line_frequency': 2}


def test_a_lock_value_the_camera_clamps_is_reported(webcam):
    report = webcam.lock_controls(brightness=128)
    assert report['ok'] is False
    assert report['controls']['brightness'] == {'wanted': 128, 'actual': 64}
    # The report shows what was asked for; the net keeps what the camera holds.
    assert _saved(webcam)['brightness'] == 64


def test_a_clamped_value_is_kept_as_the_camera_holds_it(webcam, camera):
    assert webcam.set_control('brightness', 128) is True
    assert camera.sets == ['brightness=64']
    assert _saved(webcam) == {'brightness': 64}


def test_lock_with_no_camera_raises(tmp_path):
    with patch('subprocess.run', side_effect=FileNotFoundError('v4l2-ctl')):
        spec = importlib.util.spec_from_file_location('webcam_controls_absent', _CONTROLS)
        controls = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(controls)
    service = svc_mod.WebcamService.__new__(svc_mod.WebcamService)
    service.state = svc_mod.WebcamStreamState(state_file=tmp_path / 'webcam_streams.json')
    with patch.object(wrapper_mod, '_controls', controls), \
            patch.object(wrapper_mod, 'WebcamService', return_value=service):
        cam = wrapper_mod.WebcamNetWrapper('led_cam', {'pin': '/dev/video8'})
        with pytest.raises(RuntimeError, match='/dev/video8'):
            cam.lock_controls()


# ---------- frames ----------

class _Snapshots(BaseHTTPRequestHandler):
    """The streamer's /snapshot: VIEW, or RAW with ?raw=1, or 503 if empty.

    Also its view API: GET /api/view answers ``view``, and POST /api/view/set
    records the body in ``posted`` and answers ``view``, or ``refusal`` as a
    400 when that is set. GET /record answers ``recording``.
    """
    empty = False
    paths = []
    frame = None        # sent as X-Lager-Frame when set
    #: (status, body, X-Lager-Video or None). A streamer from before
    #: recording has no /record.
    recording = (404, b'', None)
    view = {'zoom': 1.0, 'x': 0.5, 'y': 0.5, 'seq': 7}
    posted = []
    refusal = None

    def do_GET(self):
        type(self).paths.append(self.path)
        if self.path == '/api/view':
            if type(self).view is None:     # a streamer from before the view API
                self.send_response(404)
                self.end_headers()
            else:
                self._json(200, type(self).view)
            return
        if self.path.startswith('/record'):
            status, body, described = type(self).recording
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            if described is not None:
                self.send_header('X-Lager-Video', json.dumps(described))
            self.end_headers()
            self.wfile.write(body)
            return
        if type(self).empty:
            self.send_response(503)
            self.end_headers()
            return
        body = b'RAW' if self.path.endswith('?raw=1') else b'VIEW'
        self.send_response(200)
        self.send_header('Content-Type', 'image/jpeg')
        self.send_header('Content-Length', str(len(body)))
        if type(self).frame is not None:
            self.send_header('X-Lager-Frame', json.dumps(type(self).frame))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        type(self).posted.append((self.path, json.loads(self.rfile.read(length))))
        if type(self).refusal:
            self._json(400, {'success': False, 'error': type(self).refusal})
        else:
            self._json(200, dict(type(self).view, success=True, clamped=['zoom']))

    def _json(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def stream(webcam):
    _Snapshots.empty, _Snapshots.paths = False, []
    _Snapshots.frame, _Snapshots.posted, _Snapshots.refusal = None, [], None
    _Snapshots.view = {'zoom': 1.0, 'x': 0.5, 'y': 0.5, 'seq': 7}
    _Snapshots.recording = (404, b'', None)
    server = HTTPServer(('127.0.0.1', 0), _Snapshots)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # This test process stands in for the streamer, so the pid is alive.
    webcam._service.state.add_stream('led_cam', '/dev/video8', server.server_address[1], os.getpid())
    try:
        yield webcam
    finally:
        server.shutdown()
        server.server_close()


def test_snapshot_reads_the_running_streams_frame(stream):
    assert stream.snapshot() == b'VIEW'
    assert stream.snapshot(raw=True) == b'RAW'
    assert _Snapshots.paths == ['/snapshot', '/snapshot?raw=1']


def test_snapshot_without_a_frame_says_so(stream):
    _Snapshots.empty = True
    with pytest.raises(RuntimeError, match='no frame'):
        stream.snapshot()


def test_snapshot_of_a_stopped_stream_says_to_start_it(webcam):
    with pytest.raises(RuntimeError, match='not running'):
        webcam.snapshot()


def test_frame_decodes_the_raw_frame_by_default(stream):
    import sys
    import types

    import numpy as np

    decoded = []
    fake_cv2 = types.ModuleType('cv2')
    fake_cv2.IMREAD_COLOR = 1
    fake_cv2.imdecode = lambda buf, flags: decoded.append(bytes(buf)) or np.zeros((2, 3, 3), np.uint8)
    with patch.dict(sys.modules, {'cv2': fake_cv2}):
        image = stream.frame()
    assert image.shape == (2, 3, 3)
    assert decoded == [b'RAW']



def test_snapshot_options_reach_the_streamer_and_the_frame_is_described(stream):
    _Snapshots.frame = {'width': 960, 'height': 540, 'seq': None,
                        'region': {'x1': 0.5, 'y1': 0.5, 'x2': 1.0, 'y2': 1.0}}
    assert stream.last_frame is None
    stream.snapshot(region=(0.5, 0.5, 1, 1), max_size=1600, grid=True, fresh=True, full_res=True)
    assert _Snapshots.paths == [
        '/snapshot?region=0.5%2C0.5%2C1.0%2C1.0&max_size=1600&grid=1&fresh=1&full_res=1']
    assert stream.last_frame == _Snapshots.frame
    # A point and a zoom are another way to give the region.
    stream.snapshot(center=(0.75, 0.75), zoom=2)
    assert _Snapshots.paths[-1] == '/snapshot?region=0.5%2C0.5%2C1.0%2C1.0'


def test_a_stream_from_before_the_options_is_not_taken_for_one_that_has_them(stream):
    # The older streamer sends no description, and for anything but ``raw``
    # it sends the stream's own picture whatever was asked.
    _Snapshots.frame = None
    assert stream.snapshot() == b'VIEW' and stream.last_frame is None
    assert stream.snapshot(raw=True) == b'RAW'
    with pytest.raises(RuntimeError, match='started by an older box version'):
        stream.snapshot(region=(0, 0, 0.5, 0.5))
    _Snapshots.view = None
    with pytest.raises(RuntimeError, match='has no view control'):
        stream.view()


def test_numpy_numbers_are_taken_as_numbers(stream):
    import numpy as np

    _Snapshots.frame = {'width': 1}
    stream.snapshot(region=np.array([0.5, 0.5, 1.0, 1.0], dtype=np.float64))
    assert _Snapshots.paths[-1] == '/snapshot?region=0.5%2C0.5%2C1.0%2C1.0'
    stream.set_view(x=np.float32(0.25), zoom=np.int64(2))
    assert _Snapshots.posted[-1] == ('/api/view/set', {'x': 0.25, 'zoom': 2.0})


def test_a_snapshot_that_fails_leaves_no_earlier_description(stream):
    _Snapshots.frame = {'width': 640, 'height': 480}
    stream.snapshot()
    _Snapshots.empty = True
    with pytest.raises(RuntimeError):
        stream.snapshot()
    assert stream.last_frame is None


def test_a_snapshot_option_that_cannot_be_used_is_refused_before_any_request(stream):
    with pytest.raises(ValueError, match='region is empty'):
        stream.snapshot(region=(0.5, 0.5, 0.5, 0.9))
    with pytest.raises(ValueError, match='raw'):
        stream.snapshot(raw=True, grid=True)
    assert _Snapshots.paths == []


def test_view_reads_and_set_view_sends_the_changes(stream):
    assert stream.view() == {'zoom': 1.0, 'x': 0.5, 'y': 0.5}
    changed = stream.set_view(region=(0.5, 0.3, 0.7, 0.5), rotate=90)
    assert _Snapshots.posted == [
        ('/api/view/set', {'region': [0.5, 0.3, 0.7, 0.5], 'rotate': 90})]
    assert changed == {'zoom': 1.0, 'x': 0.5, 'y': 0.5, 'clamped': ['zoom']}


def test_a_view_the_stream_refuses_raises_its_reason(stream):
    _Snapshots.refusal = 'rotate must be 0, 90, 180 or 270'
    with pytest.raises(ValueError, match='rotate must be 0, 90, 180 or 270'):
        stream.set_view(rotate=45)


def test_view_of_a_stopped_stream_says_to_start_it(webcam):
    with pytest.raises(RuntimeError, match='not running'):
        webcam.view()


# ---------- recordings ----------

VIDEO = {'width': 320, 'height': 240, 'fps': 10.0, 'frames': 20, 'camera_frames': 15,
         'stalled_s': 0.1, 'duration_s': 2.0, 'truncated': None, 'codec': 'mp4v'}


def test_record_writes_the_streams_video_and_describes_it(stream, tmp_path):
    import urllib.request

    _Snapshots.recording = (200, b'an-mp4', VIDEO)
    out = tmp_path / 'clip.mp4'
    with patch.object(urllib.request, 'urlopen', wraps=urllib.request.urlopen) as urlopen:
        assert stream.record(2, str(out), fps=10, max_size=320) == str(out)
    assert out.read_bytes() == b'an-mp4'
    assert stream.last_video == VIDEO
    assert _Snapshots.paths == ['/record?duration=2.0&fps=10.0&max_size=320']
    # The stream answers when the recording is over.
    assert urlopen.call_args.kwargs == {'timeout': 2.0 + wrapper_mod._controls.RECORD_WAIT_S}


def test_numpy_numbers_are_recording_options(stream, tmp_path):
    import numpy as np

    _Snapshots.recording = (200, b'an-mp4', VIDEO)
    stream.record(np.float64(2), str(tmp_path / 'clip.mp4'), fps=np.int64(10),
                  max_size=np.int64(320))
    assert _Snapshots.paths == ['/record?duration=2.0&fps=10.0&max_size=320']


def test_a_folder_that_does_not_exist_is_found_before_the_recording(stream, tmp_path):
    _Snapshots.recording = (200, b'an-mp4', VIDEO)
    with pytest.raises(FileNotFoundError, match='does not exist'):
        stream.record(1, str(tmp_path / 'missing' / 'clip.mp4'))
    assert _Snapshots.paths == []


def test_a_video_the_stream_does_not_describe_is_not_saved(stream, tmp_path):
    _Snapshots.recording = (200, b'an-mp4', None)
    with pytest.raises(RuntimeError, match='did not describe its video'):
        stream.record(1, str(tmp_path / 'clip.mp4'))
    assert not (tmp_path / 'clip.mp4').exists() and stream.last_video is None


def test_record_without_a_path_writes_into_the_output_dir(stream, tmp_path, monkeypatch):
    monkeypatch.setenv('LAGER_OUTPUT_DIR', str(tmp_path))
    import lager.run_assertions as run_assertions
    monkeypatch.setattr(run_assertions, '_OUTPUT_ENV', 'LAGER_OUTPUT_DIR')
    _Snapshots.recording = (200, b'an-mp4', VIDEO)
    assert stream.record() == str(tmp_path / 'led_cam.mp4')
    assert (tmp_path / 'led_cam.mp4').read_bytes() == b'an-mp4'
    assert _Snapshots.paths == ['/record?duration=5.0']


@pytest.mark.parametrize('status,body,error,says', [
    (409, b'A recording of this stream is already running.', RuntimeError, 'already running'),
    (503, b'No frame available', RuntimeError, 'No frame available'),
    (400, b'fps must be from 1 to 60', ValueError, 'fps must be from 1 to 60'),
    (404, b'', RuntimeError, 'older box version that has no recording'),
])
def test_a_recording_the_stream_does_not_make_raises_its_reason(
        stream, tmp_path, status, body, error, says):
    _Snapshots.recording = (200, b'an-mp4', VIDEO)
    stream.record(1, str(tmp_path / 'earlier.mp4'))
    _Snapshots.recording = (status, body, None)
    with pytest.raises(error, match=says):
        stream.record(1, str(tmp_path / 'clip.mp4'))
    assert not (tmp_path / 'clip.mp4').exists()
    assert stream.last_video is None            # not the earlier recording's


def test_a_recording_that_cannot_be_asked_for_is_refused_before_any_request(stream, tmp_path):
    for options, says in ((dict(duration=0.1), 'duration must be from'),
                          (dict(duration=5, fps=0), 'fps must be from'),
                          (dict(duration=5, max_size=1.5), 'max_size must be')):
        with pytest.raises(ValueError, match=says):
            stream.record(path=str(tmp_path / 'clip.mp4'), **options)
    assert _Snapshots.paths == []


def test_record_of_a_stopped_stream_says_to_start_it(webcam):
    with pytest.raises(RuntimeError, match='not running'):
        webcam.record(1)
