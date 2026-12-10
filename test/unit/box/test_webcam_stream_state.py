# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for the webcam stream state file and the streamer template
(box/lager/automation/webcam/service.py).

The module is loaded straight from its file so the test does not drag in
the `lager` package (and its hardware-only imports). Covered:

  - the per-stream record carries ``source`` / ``started_by`` and readers
    tolerate state files written before those keys existed
  - ``start_stream`` threads the origin through to the record
  - the generated streamer script still compiles (its f-string doubles
    every brace, so an edit that gets one wrong only fails on the box)
    and serves ``/snapshot``
  - the generated server run in this process: the viewer page, the camera
    controls, ``/api/view`` and ``/api/view/set``, and the stills that
    ``/snapshot`` makes
  - ``/record`` against the stand-in camera: the video's rate and size,
    one recording at a time, and what is answered when none can be made
  - the capture thread run against a stand-in camera: a snapshot waits for
    a frame that shows the view as it is, a full-resolution still leaves
    the stream in its own mode, and a thread that ended is started again
  - a camera that stops delivering (unplugged, USB reset) is let go, its
    rate drops to 0, no old frame is passed off as new, and a snapshot or a
    viewer left open finds it again, under another /dev/videoN if need be
"""

import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

_SERVICE = Path(__file__).resolve().parents[3] / 'box' / 'lager' / 'automation' / 'webcam' / 'service.py'


@pytest.fixture(scope='module')
def svc_mod():
    spec = importlib.util.spec_from_file_location('webcam_service_under_test', _SERVICE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_add_stream_persists_origin(svc_mod, tmp_path):
    state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json')
    state.add_stream('cam1', '/dev/video0', 8086, 4242, source='cli', started_by='alice')
    on_disk = json.loads((tmp_path / 'streams.json').read_text())
    assert on_disk['cam1']['source'] == 'cli'
    assert on_disk['cam1']['started_by'] == 'alice'
    assert on_disk['cam1']['port'] == 8086


def test_add_stream_without_origin_writes_nulls(svc_mod, tmp_path):
    state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json')
    state.add_stream('cam1', '/dev/video0', 8086, 4242)
    on_disk = json.loads((tmp_path / 'streams.json').read_text())
    assert on_disk['cam1']['source'] is None
    assert on_disk['cam1']['started_by'] is None


def _service(svc_mod, tmp_path):
    # WebcamService() would create /etc/lager on construction; bypass it and
    # point the state at a temp file instead.
    svc = svc_mod.WebcamService.__new__(svc_mod.WebcamService)
    svc.state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json')
    return svc


def test_start_stream_threads_origin_into_info(svc_mod, tmp_path):
    svc = _service(svc_mod, tmp_path)
    # start_stream checks the device node exists; a real temp file stands in
    # for /dev/video0 so nothing global has to be patched.
    device = tmp_path / 'video0'
    device.touch()
    with patch.object(svc, '_start_streaming_process', return_value=4242), \
            patch.object(svc, '_is_process_alive', return_value=True), \
            patch.object(svc, '_wait_until_serving'):
        res = svc.start_stream('cam1', str(device), '10.0.0.5',
                               source='api', started_by='bob')
        info = svc.get_stream_info('cam1', '10.0.0.5')
    assert res['port'] == 8086 and res['already_running'] is False
    assert info['source'] == 'api'
    assert info['started_by'] == 'bob'
    assert info['url'] == 'http://10.0.0.5:8086/'


def test_start_returns_once_the_stream_answers(svc_mod, tmp_path):
    import socket
    import threading
    import time

    svc = _service(svc_mod, tmp_path)
    late = socket.socket()
    late.bind(('127.0.0.1', 0))
    port = late.getsockname()[1]

    def listen_later():
        time.sleep(0.4)                # a stream slow to load OpenCV
        late.listen(1)
    threading.Thread(target=listen_later, daemon=True).start()
    start = time.time()
    with patch.object(svc, '_is_process_alive', return_value=True):
        svc._wait_until_serving(port, 4242, timeout=5)
    assert 0.3 < time.time() - start < 3
    late.close()


def test_a_stream_that_dies_as_it_starts_is_reported_with_its_log(svc_mod, tmp_path):
    svc = _service(svc_mod, tmp_path)
    port = 58199
    Path(f'/tmp/webcam_stream_{port}.log').write_text(
        'Webcam server started on port 58199\nImportError: no module named cv2\n')
    try:
        with patch.object(svc, '_is_process_alive', return_value=False):
            with pytest.raises(RuntimeError, match='ended as it started.*no module named cv2'):
                svc._wait_until_serving(port, 4242, timeout=5)
    finally:
        os.remove(f'/tmp/webcam_stream_{port}.log')


def test_get_stream_info_tolerates_pre_origin_state(svc_mod, tmp_path):
    # A state file from before the origin fields existed.
    (tmp_path / 'streams.json').write_text(json.dumps({
        'cam1': {'video_device': '/dev/video0', 'port': 8086, 'pid': 1,
                 'started_at': 0, 'zoom': 1.0, 'focus_mode': 'auto',
                 'focus_value': 0, 'brightness': 128}}))
    svc = _service(svc_mod, tmp_path)
    with patch.object(svc, '_is_process_alive', return_value=True):
        info = svc.get_stream_info('cam1', '10.0.0.5')
    assert info['source'] is None
    assert info['started_by'] is None


def _service(svc_mod, tmp_path):
    svc = svc_mod.WebcamService.__new__(svc_mod.WebcamService)
    svc.state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json',
                                          settings_file=tmp_path / 'settings.json')
    return svc


def _cmdline(text):
    """Stand in for /proc/<pid>/cmdline."""
    from unittest.mock import mock_open
    return patch('builtins.open', mock_open(read_data=text.replace(' ', '\0').encode()))


def test_a_recycled_pid_is_not_taken_for_the_stream(svc_mod, tmp_path):
    """The state file is in /etc/lager and outlives the container; pids start
    over, so a saved pid can name another process after an update."""
    svc = _service(svc_mod, tmp_path)
    with patch.object(svc_mod.os, 'kill'), _cmdline('python3 -m lager.debug.service'):
        assert svc._is_process_alive(1072, 8086) is False
    with patch.object(svc_mod.os, 'kill'), _cmdline('python3 /tmp/webcam_stream_8086.py'):
        assert svc._is_process_alive(1072, 8086) is True


def test_without_proc_existence_is_enough(svc_mod, tmp_path):
    svc = _service(svc_mod, tmp_path)
    with patch.object(svc_mod.os, 'kill'), \
            patch('builtins.open', side_effect=FileNotFoundError):
        assert svc._is_process_alive(1072, 8086) is True
    with patch.object(svc_mod.os, 'kill', side_effect=ProcessLookupError):
        assert svc._is_process_alive(1072, 8086) is False


def test_stop_does_not_signal_a_pid_that_is_no_longer_the_stream(svc_mod, tmp_path):
    svc = _service(svc_mod, tmp_path)
    svc.state.add_stream('LED_CAM', '/dev/video0', 8086, 1072)
    sent = []

    def kill(pid, sig):
        sent.append(sig)

    with patch.object(svc_mod.os, 'kill', kill), \
            patch.object(svc_mod.time, 'sleep'), \
            _cmdline('python3 -m lager.debug.service'):
        svc.stop_stream('LED_CAM')
    assert [sig for sig in sent if sig != 0] == [], "SIGTERM went to an unrelated process"
    assert svc.state.get_stream('LED_CAM') is None


def test_generated_streamer_compiles_and_serves_snapshot(svc_mod, tmp_path):
    port = 58086
    script_path = f'/tmp/webcam_stream_{port}.py'
    svc = _service(svc_mod, tmp_path)
    completed = svc_mod.subprocess.CompletedProcess(args='', returncode=0, stdout='999\n', stderr='')
    try:
        with patch.object(svc_mod.subprocess, 'run', return_value=completed), \
                patch.object(svc_mod.os, 'chmod'):
            pid = svc._start_streaming_process('/dev/video0', port, 'cam1', '10.0.0.5')
        assert pid == 999
        source = Path(script_path).read_text()
        compile(source, script_path, 'exec')  # every brace in the template survived
        assert '/snapshot' in source
        assert 'image/jpeg' in source
        assert 'No frame available' in source
        # Only the streamer that got the port removes the files named for it.
        assert source.index('\nremove_stale_recordings()\n') > source.index(
            '\nserver = ThreadedHTTPServer')
    finally:
        if os.path.exists(script_path):
            os.remove(script_path)


# A camera's controls as v4l2-ctl --list-ctrls-menus prints them: the
# global-shutter camera's ranges (brightness -64..64, focus 0..1023), with
# autofocus off at 383.
CAMERA_CTRLS = """
                     brightness 0x00980900 (int)    : min=-64 max=64 step=1 default=0 value=0 flags=0x00001000
        white_balance_automatic 0x0098090c (bool)   : default=1 value=0
      white_balance_temperature 0x0098091a (int)    : min=2800 max=6500 step=1 default=4600 value=4600 flags=0x00001000
                 focus_absolute 0x009a090a (int)    : min=0 max=1023 step=1 default=0 value=383 flags=0x00001000
     focus_automatic_continuous 0x009a090c (bool)   : default=1 value=0
"""


class FakeV4l2:
    """v4l2-ctl for the streamer: lists CAMERA_CTRLS, records every -c."""

    def __init__(self):
        self.sets = []

    def __call__(self, args, **_kwargs):
        import subprocess
        if isinstance(args, list) and '-c' in args:
            self.sets.append(args[args.index('-c') + 1])
            return subprocess.CompletedProcess(args, 0, '', '')
        if isinstance(args, list) and '--list-ctrls-menus' in args:
            return subprocess.CompletedProcess(args, 0, CAMERA_CTRLS, '')
        return subprocess.CompletedProcess(args, 0, '', '')


def _load_streamer(svc_mod, tmp_path, port, records=None, settings=None, v4l2=None):
    """Render the streamer as the box does and run it up to its server.

    ``records`` and ``settings`` are written to the state and settings files
    first, so what the script does as it starts can be checked. v4l2-ctl is
    ``v4l2`` (default: a call that answers nothing), and cv2 a bare stand-in.
    """
    import sys
    import types

    script_path = f'/tmp/webcam_stream_{port}.py'
    svc = _service(svc_mod, tmp_path)
    completed = svc_mod.subprocess.CompletedProcess(args='', returncode=0, stdout='999\n', stderr='')
    with patch.object(svc_mod.subprocess, 'run', return_value=completed), \
            patch.object(svc_mod.os, 'chmod'):
        svc._start_streaming_process('/dev/video0', port, 'cam1', '10.0.0.5')
    try:
        source = Path(script_path).read_text()
    finally:
        os.remove(script_path)
    body = source.split('\nserver = ThreadedHTTPServer')[0]

    if records is not None:
        svc.state.save(records)
    if settings is not None:
        svc.state.save_settings(settings)
    ns = {'__name__': 'webcam_streamer_under_test'}
    run = patch('subprocess.run', side_effect=v4l2) if v4l2 else patch('subprocess.run', return_value=completed)
    with patch.dict(sys.modules, {'cv2': types.ModuleType('cv2')}), run:
        exec(compile(body, script_path, 'exec'), ns)
    assert ns['STATE_FILE'] == str(svc.state.state_file)
    assert ns['SETTINGS_FILE'] == str(svc.state.settings_file)
    return ns


def _serve(ns):
    import threading
    server = ns['ThreadedHTTPServer'](('127.0.0.1', 0), ns['StreamingHandler'])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def streamer(svc_mod, tmp_path):
    """The generated streamer's HTTP server, running in this process.

    The script is rendered as the box renders it, then run up to the line
    that starts its server, with a stand-in cv2 and v4l2-ctl calls patched
    out. Its own handler is then served on a free local port, so requests
    exercise the real routing rather than a reading of its source.
    """
    import threading

    port = 58087
    ns = _load_streamer(svc_mod, tmp_path, port, records={
        'cam1': {'video_device': '/dev/video0', 'port': port, 'pid': 1,
                 'source': 'cli', 'started_by': 'alice'},
        'cam2': {'video_device': '/dev/video2', 'port': port + 1, 'pid': 2},
    })

    server = ns['ThreadedHTTPServer'](('127.0.0.1', 0), ns['StreamingHandler'])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield ns, f'http://127.0.0.1:{server.server_address[1]}'
    finally:
        server.shutdown()
        server.server_close()


def _get(url):
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get('Content-Type'), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get('Content-Type'), err.read()


def test_viewer_page_is_served_from_the_static_files(streamer):
    _ns, base = streamer
    status, ctype, body = _get(base + '/')
    assert status == 200 and ctype.startswith('text/html')
    page = (Path(__file__).resolve().parents[3] / 'box' / 'lager' / 'static'
            / 'webcam' / 'index.html').read_bytes()
    assert body == page
    for name, kind in (('webcam.css', 'text/css'), ('webcam.js', 'text/javascript')):
        status, ctype, body = _get(f'{base}/static/{name}')
        assert status == 200, name
        assert ctype.startswith(kind), ctype
        assert body


@pytest.mark.parametrize('path', [
    '/static/../service.py',
    '/static/..%2Fservice.py',
    '/static/index.html/../../etc/passwd',
    '/static/missing.js',
    '/static/',
])
def test_only_the_named_static_files_are_served(streamer, path):
    _ns, base = streamer
    status, _ctype, _body = _get(base + path)
    assert status == 404


def test_api_info_describes_the_stream(streamer):
    ns, base = streamer
    status, ctype, body = _get(base + '/api/info')
    assert status == 200 and ctype == 'application/json'
    info = json.loads(body)
    assert info['net'] == 'cam1'
    assert info['video_device'] == '/dev/video0'
    assert info['port'] == 58087
    assert info['source'] == 'cli' and info['started_by'] == 'alice'
    # Before the first frame there is no size and no age to report.
    assert info['frame_age'] is None and info['width'] is None

    import time
    ns['frame_width'], ns['frame_height'] = 640, 480
    ns['last_frame_at'] = time.time() - 5
    info = json.loads(_get(base + '/api/info')[2])
    assert (info['width'], info['height']) == (640, 480)
    assert 4.5 < info['frame_age'] < 10


def test_api_info_survives_a_missing_state_file(streamer, tmp_path):
    ns, base = streamer
    ns['STATE_FILE'] = str(tmp_path / 'gone.json')
    info = json.loads(_get(base + '/api/info')[2])
    assert info['net'] == 'cam1'
    assert info['started_by'] is None


def test_api_streams_lists_every_stream_in_the_state_file(streamer):
    _ns, base = streamer
    data = json.loads(_get(base + '/api/streams')[2])
    assert data['current'] == 'cam1'
    assert data['streams'] == [{'name': 'cam1', 'port': 58087},
                               {'name': 'cam2', 'port': 58088}]


def _post(url, body):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b'{}')


def _record(ns):
    """cam1's saved settings, as the streamer wrote them."""
    return json.loads(Path(ns['SETTINGS_FILE']).read_text())['cam1']


def test_pan_and_orientation_are_kept_in_the_settings_file(streamer):
    ns, base = streamer
    status, body = _post(base + '/api/pan/set', {'x': 0.2, 'y': 0.9})
    assert status == 200
    # At 1x there is nothing to pan, so the reported pan is the middle; the
    # asked-for one is kept for when the picture is zoomed.
    assert (body['view']['pan_x'], body['view']['pan_y']) == (0.5, 0.5)
    assert _record(ns)['view']['pan_x'] == 0.2

    status, body = _post(base + '/api/orientation/set', {'rotate': 90, 'flip_h': True, 'flip_v': 'no'})
    assert status == 200
    assert body['view']['rotate'] == 90 and body['view']['flip_h'] is True
    assert body['view']['flip_v'] is False
    info = json.loads(_get(base + '/api/info')[2])
    assert info['view']['rotate'] == 90


@pytest.mark.parametrize('path', ['/api/zoom/in', '/api/zoom/out', '/api/zoom/reset', '/api/focus/auto'])
def test_bodiless_endpoints_accept_a_body(streamer, path):
    # Answering before reading a sent body reset the connection.
    _ns, base = streamer
    status, body = _post(base + path, {})
    assert status == 200 and body['success'] is not None


def test_zoom_reset_recentres_the_pan(streamer):
    ns, base = streamer
    _post(base + '/api/pan/set', {'x': 0.1, 'y': 0.1})
    _post(base + '/api/zoom/reset', {})
    assert (_record(ns)['view']['pan_x'], _record(ns)['view']['pan_y']) == (0.5, 0.5)


def test_a_mode_set_before_capture_starts_is_used_at_once(streamer):
    ns, base = streamer
    status, body = _post(base + '/api/mode/set', {'width': 1280, 'height': 720, 'fps': 30})
    assert status == 200 and body['success']
    info = json.loads(_get(base + '/api/info')[2])
    assert info['mode'] == {'width': 1280, 'height': 720, 'fps': 30}
    assert _record(ns)['mode'] == {'width': 1280, 'height': 720, 'fps': 30}


def test_a_mode_the_camera_does_not_list_is_refused(streamer):
    ns, base = streamer
    ns['controls'].list_modes = lambda device: [{'width': 640, 'height': 480, 'fps': [30]}]
    status, body = _post(base + '/api/mode/set', {'width': 3840, 'height': 2160, 'fps': 30})
    assert status == 400
    assert '3840x2160 at 30 fps' in body['error']
    status, _body = _post(base + '/api/mode/set', {'width': 'big'})
    assert status == 400


def test_unknown_controls_are_refused(streamer):
    _ns, base = streamer
    status, _body = _post(base + '/api/controls/set', {'control': 'tilt', 'value': 9})
    assert status == 400
    status, _body = _post(base + '/api/controls/set', {'control': 'gain'})
    assert status == 400


class _FakeCap:
    """A camera that delivers frames only in the sizes it was built for."""

    def __init__(self, mode, works):
        self.mode, self.works, self.released = mode, works, False

    def read(self):
        if not self.works:
            return False, None
        return True, np.zeros((self.mode['height'], self.mode['width'], 3), dtype=np.uint8)

    def release(self):
        self.released = True


def test_switch_mode_moves_to_a_mode_the_camera_streams(streamer):
    ns, _base = streamer
    ns['open_camera'] = lambda mode: _FakeCap(mode, works=True)
    old_cap = _FakeCap({'width': 640, 'height': 480}, True)
    new = {'width': 1280, 'height': 720, 'fps': 30}
    cap, mode = ns['switch_mode'](old_cap, {'width': 640, 'height': 480, 'fps': 30}, new)
    assert mode == new and old_cap.released
    assert ns['get_mode']() == (new, None)
    assert _record(ns)['mode'] == new


def test_switch_mode_falls_back_when_the_camera_refuses(streamer):
    ns, _base = streamer
    old = {'width': 640, 'height': 480, 'fps': 30}
    new = {'width': 3840, 'height': 2160, 'fps': 30}
    ns['open_camera'] = lambda mode: _FakeCap(mode, works=mode == old)
    ns['first_frame'].__defaults__ = (0.2,)
    cap, mode = ns['switch_mode'](_FakeCap(old, True), old, new)
    assert mode == old and cap.mode == old
    current, error = ns['get_mode']()
    assert current == old
    assert error == 'The camera would not stream 3840x2160 at 30 fps, so it stays at 640x480 at 30 fps.'


def test_switch_mode_falls_back_when_the_camera_picks_another_size(streamer):
    ns, _base = streamer
    old = {'width': 640, 'height': 480, 'fps': 30}
    # Asked for 1920x1080, the camera quietly delivers 640x480.
    ns['open_camera'] = lambda mode: _FakeCap(old, works=True)
    _cap, mode = ns['switch_mode'](_FakeCap(old, True), old, {'width': 1920, 'height': 1080, 'fps': 30})
    assert mode == old
    assert ns['get_mode']()[1].startswith('The camera would not stream 1920x1080')


def test_transform_rotates_then_crops_to_the_pan(streamer):
    ns, base = streamer
    seen = []

    def resize(img, size, interpolation=None):
        seen.append((img.shape[:2], size))
        return np.zeros((size[1], size[0], 3), dtype=np.uint8)
    ns['cv2'].resize = resize
    ns['cv2'].INTER_LINEAR = 1
    # Stand-ins for the OpenCV calls orient makes, done the numpy way.
    ns['cv2'].ROTATE_90_CLOCKWISE, ns['cv2'].ROTATE_180, ns['cv2'].ROTATE_90_COUNTERCLOCKWISE = 1, 2, 3
    ns['cv2'].rotate = lambda img, code: np.ascontiguousarray(np.rot90(img, -code))
    ns['cv2'].flip = lambda img, code: np.ascontiguousarray(
        img[:, ::-1] if code == 1 else img[::-1] if code == 0 else img[::-1, ::-1])

    def transform(frame):
        return ns['transform'](frame, ns['render_state']())

    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    assert transform(frame) is frame          # nothing to do
    _post(base + '/api/orientation/set', {'rotate': 90})
    assert transform(frame).shape == (640, 480, 3)
    _post(base + '/api/zoom/set', {'zoom': 2.0})
    out = transform(frame)
    # The turned 480x640 frame, cropped to half each way, scaled back up.
    assert seen == [((320, 240), (480, 640))]
    assert out.shape == (640, 480, 3)


# ---------- what a stream start does to the camera ----------

def test_a_stream_start_writes_no_control_nobody_set(svc_mod, tmp_path):
    # Settings made outside lager (a fixed focus, a locked brightness) must
    # survive a stream start: nothing saved means nothing written.
    v4l2 = FakeV4l2()
    _load_streamer(svc_mod, tmp_path, 58090, v4l2=v4l2)
    assert v4l2.sets == []


def test_an_older_records_focus_and_brightness_defaults_are_not_applied(svc_mod, tmp_path):
    # An older box wrote focus_mode "auto" and brightness 128 into every new
    # record, wanted or not. They were defaults, never a user's choice.
    v4l2 = FakeV4l2()
    _load_streamer(svc_mod, tmp_path, 58091, v4l2=v4l2, records={
        'cam1': {'video_device': '/dev/video0', 'port': 58091, 'pid': 1, 'zoom': 1.0,
                 'focus_mode': 'auto', 'focus_value': 0, 'brightness': 128}})
    assert v4l2.sets == []


def test_saved_controls_are_put_back_at_start_switches_first(svc_mod, tmp_path):
    v4l2 = FakeV4l2()
    _load_streamer(svc_mod, tmp_path, 58092, v4l2=v4l2, settings={
        'cam1': {'controls': {'focus': 383, 'focus_auto': False, 'brightness': 0}}})
    assert v4l2.sets == ['focus_automatic_continuous=0', 'focus_absolute=383', 'brightness=0']


def test_settings_an_older_box_kept_in_the_record_are_still_read(svc_mod, tmp_path):
    ns = _load_streamer(svc_mod, tmp_path, 58093, records={
        'cam1': {'video_device': '/dev/video0', 'port': 58093, 'pid': 1, 'zoom': 2.5,
                 'view': {'rotate': 180}}})
    assert ns['get_zoom']() == 2.5
    assert ns['get_view']()['rotate'] == 180


@pytest.fixture
def camera_streamer(svc_mod, tmp_path):
    """The streamer serving a camera with CAMERA_CTRLS' ranges."""
    v4l2 = FakeV4l2()
    ns = _load_streamer(svc_mod, tmp_path, 58094, v4l2=v4l2)
    server = _serve(ns)
    try:
        yield ns, f'http://127.0.0.1:{server.server_address[1]}', v4l2
    finally:
        server.shutdown()
        server.server_close()


def test_focus_reports_and_takes_the_cameras_own_range(camera_streamer):
    ns, base, v4l2 = camera_streamer
    focus = json.loads(_get(base + '/api/focus')[2])
    assert focus == {'mode': 'manual', 'value': 383, 'min': 0, 'max': 1023, 'step': 1}
    status, body = _post(base + '/api/focus/manual', {'value': 383})
    assert status == 200 and body['success'] is True
    # Beyond the 0..255 an older box clamped every camera to.
    assert v4l2.sets == ['focus_automatic_continuous=0', 'focus_absolute=383']
    assert _record(ns)['controls'] == {'focus_auto': False, 'focus': 383}


def test_manual_focus_without_a_value_keeps_the_distance(camera_streamer):
    _ns, base, v4l2 = camera_streamer
    status, body = _post(base + '/api/focus/manual', {})
    assert status == 200 and body['success'] is True
    assert v4l2.sets == ['focus_automatic_continuous=0']
    status, _body = _post(base + '/api/focus/manual', {'value': 'far'})
    assert status == 400


def test_autofocus_is_saved_as_a_switch(camera_streamer):
    ns, base, v4l2 = camera_streamer
    _post(base + '/api/focus/auto', {})
    assert v4l2.sets == ['focus_automatic_continuous=1']
    assert _record(ns)['controls'] == {'focus_auto': True}


def test_brightness_is_clamped_to_the_cameras_range(camera_streamer):
    ns, base, v4l2 = camera_streamer
    brightness = json.loads(_get(base + '/api/brightness')[2])
    assert brightness == {'value': 0, 'min': -64, 'max': 64, 'step': 1}
    status, body = _post(base + '/api/brightness/set', {'value': 128})
    assert status == 200 and body['success'] is True
    assert v4l2.sets == ['brightness=64']
    # Saved as the camera holds it, not as asked for.
    assert _record(ns)['controls'] == {'brightness': 64}
    assert _post(base + '/api/brightness/set', {})[1]['success'] is False


def test_a_clamped_control_is_saved_as_the_camera_holds_it(camera_streamer):
    ns, base, v4l2 = camera_streamer
    status, body = _post(base + '/api/controls/set', {'control': 'brightness', 'value': -100})
    assert status == 200 and body['success'] is True
    assert v4l2.sets == ['brightness=-64']
    assert _record(ns)['controls'] == {'brightness': -64}


def test_every_named_control_can_be_set_and_is_saved(camera_streamer):
    ns, base, v4l2 = camera_streamer
    status, body = _post(base + '/api/controls/set',
                         {'control': 'white_balance_temperature', 'value': 5000})
    assert status == 200 and body['success'] is True
    assert body['controls']['white_balance_temperature']['auto'] is False
    _post(base + '/api/controls/set', {'control': 'white_balance_auto', 'value': 1})
    assert v4l2.sets == ['white_balance_temperature=5000', 'white_balance_automatic=1']
    assert _record(ns)['controls'] == {'white_balance_temperature': 5000,
                                       'white_balance_auto': True}


def test_raw_snapshot_is_the_frame_before_the_view(camera_streamer):
    ns, base, _v4l2 = camera_streamer
    raw = np.full((4, 6, 3), 7, dtype=np.uint8)
    encoded = []

    def imencode(ext, frame, params):
        encoded.append((ext, frame, params))
        return True, np.frombuffer(b'RAWJPEG', dtype=np.uint8)
    ns['cv2'].imencode = imencode
    ns['cv2'].IMWRITE_JPEG_QUALITY = 1
    ns['capture_started'] = True       # no capture thread: the frames are set here
    ns['latest_jpeg'], ns['latest_raw'] = b'VIEWJPEG', raw
    _made_with_the_view_as_it_is(ns)

    assert _get(base + '/snapshot')[2] == b'VIEWJPEG'
    assert encoded == []               # the view's JPEG is already made
    status, ctype, body = _get(base + '/snapshot?raw=1')
    assert (status, ctype, body) == (200, 'image/jpeg', b'RAWJPEG')
    assert encoded[0][1] is raw


def test_camera_model_follows_a_by_id_link(svc_mod, tmp_path):
    ns = _load_streamer(svc_mod, tmp_path, 58095)
    node = tmp_path / 'video8'
    node.touch()
    link = tmp_path / 'usb-Global_Shutter_Camera-video-index0'
    link.symlink_to(node)
    ns['VIDEO_DEVICE'] = str(link)
    opened = []
    real_open = open

    def fake_open(path, *args, **kwargs):
        opened.append(path)
        return real_open(os.devnull, *args, **kwargs)
    ns['open'] = fake_open
    ns['camera_model']()
    assert opened == ['/sys/class/video4linux/video8/name']


# ---------- settings outlive the stream ----------

def test_settings_survive_a_stop_and_follow_a_rename(svc_mod, tmp_path):
    state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json')
    assert state.settings_file == tmp_path / 'webcam_settings.json'
    state.add_stream('cam1', '/dev/video8', 8086, 4242)
    state.save_controls('cam1', {'focus_auto': False, 'focus': 383})
    state.save_controls('cam1', {'gain': 0})
    state.remove_stream('cam1')
    assert state.get_stream('cam1') is None
    assert state.get_settings('cam1')['controls'] == {'focus_auto': False, 'focus': 383, 'gain': 0}
    # A stopped net's settings move with it too, though there is no stream.
    assert state.rename_stream('cam1', 'led_cam') is False
    assert state.get_settings('cam1') == {}
    assert state.get_settings('led_cam')['controls']['focus'] == 383


def test_a_new_stream_record_carries_no_camera_settings(svc_mod, tmp_path):
    state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json')
    state.add_stream('cam1', '/dev/video8', 8086, 4242)
    record = state.get_stream('cam1')
    assert not {'focus_mode', 'focus_value', 'brightness', 'zoom'} & set(record)


def test_a_corrupt_settings_file_reads_as_empty(svc_mod, tmp_path):
    state = svc_mod.WebcamStreamState(state_file=tmp_path / 'streams.json')
    state.settings_file.write_text('{not json')
    assert state.get_settings('cam1') == {}
    state.settings_file.write_text('[1, 2]')
    assert state.load_settings() == {}


# ---------- the view in one step ----------

def test_api_view_reports_the_view_under_the_names_it_takes(streamer):
    _ns, base = streamer
    view = json.loads(_get(base + '/api/view')[2])
    assert view == {'zoom': 1.0, 'x': 0.5, 'y': 0.5, 'rotate': 0, 'flip_h': False,
                    'flip_v': False, 'region': {'x1': 0.0, 'y1': 0.0, 'x2': 1.0, 'y2': 1.0},
                    'width': None, 'height': None, 'seq': 0}


def test_view_set_changes_zoom_and_pan_together_and_saves_both(streamer):
    ns, base = streamer
    status, body = _post(base + '/api/view/set', {'zoom': 4, 'x': 0.59, 'y': 0.41})
    assert status == 200 and body['success'] is True and body['clamped'] == []
    assert (body['zoom'], body['x'], body['y']) == (4.0, 0.59, 0.41)
    assert body['region'] == {'x1': 0.465, 'y1': 0.285, 'x2': 0.715, 'y2': 0.535}
    assert _record(ns)['zoom'] == 4.0
    assert _record(ns)['view']['pan_x'] == 0.59


def test_view_set_names_what_it_clamped(streamer):
    _ns, base = streamer
    status, body = _post(base + '/api/view/set', {'zoom': 10, 'x': 0.785, 'y': 0.92})
    assert status == 200
    assert (body['zoom'], body['y'], body['clamped']) == (4.0, 0.875, ['zoom', 'y'])


@pytest.mark.parametrize('update,says', [
    ({'zoom': 'abc'}, 'zoom must be a number'),
    ({'zoom': 10 ** 400}, 'zoom must be a finite number'),
    ({'pan_x': 0.3}, 'unknown field'),
    ({'rotate': 45}, 'rotate must be'),
    ([1, 2], 'JSON object'),
])
def test_view_set_refuses_what_it_cannot_apply_and_changes_nothing(streamer, update, says):
    ns, base = streamer
    _post(base + '/api/view/set', {'zoom': 2, 'x': 0.4, 'y': 0.6})
    before = _record(ns)
    status, body = _post(base + '/api/view/set', update)
    assert status == 400 and body['success'] is False
    assert says in body['error']
    assert _record(ns) == before
    assert json.loads(_get(base + '/api/view')[2])['zoom'] == 2.0


def test_a_view_that_cannot_be_saved_is_not_applied_and_says_so(streamer):
    ns, base = streamer
    _post(base + '/api/view/set', {'zoom': 2})
    ns['save_fields'] = lambda **fields: False
    status, body = _post(base + '/api/view/set', {'zoom': 4})
    assert status == 500 and body == {'success': False, 'error': 'The view could not be saved.'}
    assert json.loads(_get(base + '/api/view')[2])['zoom'] == 2.0


def test_a_reported_view_sent_back_is_not_said_to_be_clamped(streamer):
    _ns, base = streamer
    # At 3.75x the pan stops at 0.13333..., which is reported as 0.1333.
    _status, first = _post(base + '/api/view/set', {'zoom': 3.75, 'x': 0, 'y': 0})
    fields = {key: first[key] for key in ('zoom', 'x', 'y', 'rotate', 'flip_h', 'flip_v')}
    _status, again = _post(base + '/api/view/set', fields)
    assert again['clamped'] == []
    assert (again['x'], again['y']) == (first['x'], first['y'])


def test_a_pan_that_is_not_a_number_does_not_pan_to_the_edge(streamer):
    ns, base = streamer
    _post(base + '/api/view/set', {'zoom': 2, 'x': 0.4, 'y': 0.6})
    _post(base + '/api/pan/set', {'x': float('nan'), 'y': 'nan'})
    view = json.loads(_get(base + '/api/view')[2])
    assert (view['x'], view['y']) == (0.4, 0.6)


def test_a_zoom_that_is_not_a_number_does_not_zoom_to_the_limit(streamer):
    # NaN is false against every bound, so a clamp alone made it 4x.
    ns, base = streamer
    _post(base + '/api/zoom/set', {'zoom': 2})
    for value in ('nan', float('nan')):
        _post(base + '/api/zoom/set', {'zoom': value})
        assert ns['get_zoom']() == 2.0


def test_zooming_in_holds_what_the_view_reported(streamer):
    _ns, base = streamer
    # The viewer page's own pan call keeps a pan for its next zoom in.
    _post(base + '/api/pan/set', {'x': 0.2, 'y': 0.8})
    shown = json.loads(_get(base + '/api/view')[2])
    assert (shown['x'], shown['y']) == (0.5, 0.5)
    _status, body = _post(base + '/api/view/set', {'zoom': 2})
    assert (body['x'], body['y']) == (0.5, 0.5)


def test_view_changes_at_the_same_time_all_count(streamer):
    import threading

    ns, base = streamer
    _post(base + '/api/view/set', {'zoom': 4, 'x': 0.3, 'y': 0.5})
    answers = []
    threads = [threading.Thread(
        target=lambda: answers.append(_post(base + '/api/view/set', {'dx': 0.04})))
        for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # None failed to save, and none started from a view another had not
    # finished writing: 20 moves of 0.04 of a quarter-wide screen.
    assert [status for status, _body in answers] == [200] * 20
    assert json.loads(_get(base + '/api/view')[2])['x'] == pytest.approx(0.5)
    assert _record(ns)['view']['pan_x'] == pytest.approx(0.5)


def test_a_turn_keeps_the_same_part_of_the_scene_in_view(streamer):
    _ns, base = streamer
    _post(base + '/api/view/set', {'zoom': 4, 'x': 0.875, 'y': 0.25})
    status, body = _post(base + '/api/orientation/set', {'rotate': 90})
    assert status == 200
    # The point at the right of the picture, a quarter down, is at the
    # bottom, three quarters across, once the picture is turned.
    assert (body['view']['pan_x'], body['view']['pan_y']) == pytest.approx((0.75, 0.875))


# ---------- stills ----------

def _still(url, header='X-Lager-Frame'):
    """(status, X-Lager-Frame as a dict or None, body) of one /snapshot."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            described = resp.headers.get(header)
            return resp.status, json.loads(described) if described else None, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, None, err.read()


def _video(url):
    """(status, X-Lager-Video as a dict or None, body) of one /record."""
    return _still(url, header='X-Lager-Video')


class _Video:
    """A video writer whose file is JSON: the codec, the rate, the frame
    size and the top-left value of each frame written."""

    def __init__(self, path, fourcc, fps, size):
        self.path = path
        self.described = {'codec': fourcc, 'fps': fps, 'size': list(size), 'values': []}

    def isOpened(self):
        return True

    def write(self, frame):
        assert list(frame.shape[1::-1]) == self.described['size']
        self.described['values'].append(int(frame[0, 0, 0]))

    def release(self):
        Path(self.path).write_text(json.dumps(self.described))


class _Cv2:
    """The OpenCV calls a still makes, with numpy doing the work.

    A "JPEG" is JSON naming the encoded frame's size and its top-left
    value, so a test can tell which pixels a still was made from.
    """

    IMWRITE_JPEG_QUALITY, INTER_LINEAR, INTER_AREA = 1, 1, 3
    FONT_HERSHEY_SIMPLEX, LINE_AA = 0, 16
    #: What resize fills its result with: a value no camera frame here has.
    RESIZED = 255

    def __init__(self):
        self.resized, self.lines, self.labels = [], [], []

    def install(self, ns):
        for name in dir(self):
            if not name.startswith('_') and name != 'install':
                setattr(ns['cv2'], name, getattr(self, name))
        return self

    def imencode(self, _ext, frame, _params):
        described = {'height': frame.shape[0], 'width': frame.shape[1], 'value': int(frame[0, 0, 0])}
        return True, np.frombuffer(json.dumps(described).encode(), dtype=np.uint8)

    def resize(self, img, size, interpolation=None):
        self.resized.append((img.shape[:2], size, interpolation))
        return np.full((size[1], size[0], 3), self.RESIZED, dtype=np.uint8)

    def line(self, img, start, end, _color, _thick):
        self.lines.append((start, end))
        img[:] = 9          # a drawing changes the pixels it is given

    def putText(self, _img, text, *_rest):
        self.labels.append(text)

    def VideoWriter_fourcc(self, *chars):
        return ''.join(chars)

    def VideoWriter(self, path, fourcc, fps, size):
        return _Video(path, fourcc, fps, size)


def _quadrants():
    """A 480x640 frame whose four quarters are 10, 20 / 30, 40."""
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    frame[:240, :320], frame[:240, 320:] = 10, 20
    frame[240:, :320], frame[240:, 320:] = 30, 40
    return frame


def _made_with_the_view_as_it_is(ns):
    """Mark the frame in the buffer as the capture thread would one it has
    just made with the current view."""
    import time
    ns['latest_gen'], ns['latest_state'] = ns['get_gen'](), ns['render_state']()
    ns['last_frame_at'] = time.time()


@pytest.fixture
def still_streamer(streamer):
    """The streamer holding one frame, with no capture thread."""
    ns, base = streamer
    cv2 = _Cv2().install(ns)
    ns['capture_started'] = True
    ns['latest_jpeg'], ns['latest_raw'] = b'VIEWJPEG', _quadrants()
    ns['frame_width'], ns['frame_height'], ns['frame_seq'] = 640, 480, 7
    _made_with_the_view_as_it_is(ns)
    return ns, base, cv2


def test_a_plain_snapshot_says_what_it_shows(still_streamer):
    _ns, base, cv2 = still_streamer
    _post(base + '/api/view/set', {'zoom': 2, 'x': 0.75, 'y': 0.75})
    _made_with_the_view_as_it_is(_ns)
    status, frame, body = _still(base + '/snapshot')
    assert (status, body) == (200, b'VIEWJPEG')
    # The stream's own picture: the zoomed region, scaled up to the frame.
    assert 0 <= frame.pop('age') < 5
    assert frame == {'width': 640, 'height': 480, 'scale': 2.0, 'grid': False, 'raw': False,
                     'region': {'x1': 0.5, 'y1': 0.5, 'x2': 1.0, 'y2': 1.0},
                     'source': {'width': 640, 'height': 480}, 'seq': 7}


def test_a_region_still_is_cut_from_the_frame_at_its_own_pixels(still_streamer):
    ns, base, cv2 = still_streamer
    # Zoomed somewhere else: a region is of the whole picture regardless.
    _post(base + '/api/view/set', {'zoom': 4, 'x': 0.2, 'y': 0.2})
    _made_with_the_view_as_it_is(ns)
    status, frame, body = _still(base + '/snapshot?region=0.5,0.5,1,1')
    assert status == 200
    assert json.loads(body) == {'height': 240, 'width': 320, 'value': 40}
    assert cv2.resized == []                       # never scaled back up
    assert (frame['width'], frame['height'], frame['scale']) == (320, 240, 1.0)
    assert frame['region'] == {'x1': 0.5, 'y1': 0.5, 'x2': 1.0, 'y2': 1.0}
    assert ns['get_zoom']() == 4.0                 # the stream's view is untouched


def test_max_alone_is_the_streams_view_at_the_cameras_pixels(still_streamer):
    ns, base, cv2 = still_streamer
    _post(base + '/api/view/set', {'zoom': 2, 'x': 0.75, 'y': 0.75})
    _made_with_the_view_as_it_is(ns)
    _status, frame, body = _still(base + '/snapshot?max_size=1000')
    assert json.loads(body) == {'height': 240, 'width': 320, 'value': 40}
    assert frame['region'] == {'x1': 0.5, 'y1': 0.5, 'x2': 1.0, 'y2': 1.0}


@pytest.mark.parametrize('query,says', [
    ('region=0.5,0.5,0.5,0.9', 'region is empty'),
    ('max_size=4', 'max_size must be'),
    ('raw=1&grid=1', 'raw'),
])
def test_a_still_option_that_cannot_be_used_is_a_400_that_says_why(still_streamer, query, says):
    _ns, base, _cv2 = still_streamer
    status, _frame, body = _still(base + '/snapshot?' + query)
    assert status == 400 and says in body.decode()


def test_a_snapshot_does_not_show_a_view_that_has_changed_since(still_streamer):
    ns, base, _cv2 = still_streamer
    ns['wait_for_frame'].__defaults__ = (False, 0.3)
    # The frame in the buffer was made before this change, and no capture
    # thread makes another: there is nothing true to send.
    _post(base + '/api/view/set', {'zoom': 4})
    status, _frame, _body = _still(base + '/snapshot')
    assert status == 503
    # A frame made since the change is sent.
    _made_with_the_view_as_it_is(ns)
    assert _still(base + '/snapshot')[0] == 200


def test_take_still_gets_one_frame_and_puts_the_stream_back(streamer):
    ns, _base = streamer
    opened = []

    def open_camera(mode):
        opened.append(mode)
        return _FakeCap(mode, works=True)
    ns['open_camera'] = open_camera
    old = {'width': 640, 'height': 480, 'fps': 30}
    big = {'width': 1920, 'height': 1080, 'fps': 15}
    old_cap = _FakeCap(old, True)
    cap, frame, error, taken = ns['take_still'](old_cap, old, big)
    assert error is None and frame.shape[:2] == (1080, 1920)
    assert old_cap.released and cap.mode == old and not cap.released
    assert opened == [big, old]
    # The stream's own mode is neither changed nor saved.
    assert ns['get_mode']() == ({'width': 640, 'height': 480, 'fps': 30}, None)
    assert not Path(ns['SETTINGS_FILE']).exists()


def test_take_still_says_when_the_camera_will_not_deliver_the_mode(streamer):
    ns, _base = streamer
    old = {'width': 640, 'height': 480, 'fps': 30}
    # Asked for 1920x1080, the camera quietly delivers 640x480.
    ns['open_camera'] = lambda mode: _FakeCap(old, works=True)
    cap, frame, error, _taken = ns['take_still'](
        _FakeCap(old, True), old, {'width': 1920, 'height': 1080, 'fps': 15})
    assert frame is None and cap is not None
    assert error == 'The camera would not deliver a still at 1920x1080 at 15 fps.'


# The capture thread ends with the error, which the stream's log then holds.
@pytest.mark.filterwarnings('ignore::pytest.PytestUnhandledThreadExceptionWarning')
def test_a_camera_that_fails_during_a_still_still_answers_who_asked(live_streamer):
    ns, base, _opened = live_streamer
    works = ns['take_still']

    def broken(cap, mode, still_mode):
        raise OSError('the device went away')
    ns['take_still'] = broken
    status, _frame, body = _still(base + '/snapshot?full_res=1')
    # Answered at once, not after the 20 s a handler would wait.
    assert status == 503
    assert body.decode() == 'The camera failed while it took the still.'
    # And the next request finds a capture thread again.
    ns['take_still'] = works
    assert _still(base + '/snapshot?fresh=1')[0] == 200


def test_reopening_waits_for_a_camera_that_opens_and_sends_nothing(streamer):
    ns, _base = streamer
    mode = {'width': 640, 'height': 480, 'fps': 30}
    caps = [_FakeCap(mode, works=False), _FakeCap(mode, works=True)]
    opened = list(caps)
    ns['open_camera'] = lambda m: caps.pop(0)
    ns['first_frame'].__defaults__ = (0.1,)
    real_first = ns['first_frame']
    ns['first_frame'] = lambda cap, seconds=0.1: real_first(cap, 0.1)
    cap = ns['reopen_camera'](mode)
    assert cap is opened[1] and opened[0].released and not opened[1].released


def test_no_larger_mode_means_no_separate_still(streamer):
    ns, _base = streamer
    ns['controls'].list_modes = lambda device: []
    assert ns['full_res_still']() is None
    ns['controls'].list_modes = lambda device: [{'width': 640, 'height': 480, 'fps': [30]}]
    assert ns['full_res_still']() is None
    assert ns['still_jobs'].empty()


def test_a_still_nobody_waits_for_any_more_is_not_taken(streamer):
    ns, _base = streamer
    ns['controls'].list_modes = lambda device: [{'width': 1600, 'height': 1200, 'fps': [30]}]
    ns['STILL_TIMEOUT'] = 0.05
    # No capture thread runs here, so nothing answers.
    with pytest.raises(ns['StillFailed'], match='no full-resolution still'):
        ns['full_res_still']()
    # The request is still in the queue, marked as given up: the capture
    # thread does not stop the stream for it.
    assert not ns['still_jobs'].empty()
    assert ns['waiting_stills']() == []
    assert ns['still_jobs'].empty()


# ---------- the capture thread ----------

class _LiveCam:
    """A camera that delivers a frame every few milliseconds, in its mode."""

    delivers = None      # a mode to deliver whatever is asked for, or None

    def __init__(self, mode):
        self.mode = type(self).delivers or mode

    def read(self):
        import time
        time.sleep(0.004)
        return True, np.full((self.mode['height'], self.mode['width'], 3), 50, dtype=np.uint8)

    def release(self):
        pass


@pytest.fixture
def live_streamer(streamer):
    """The streamer with its capture thread running against a _LiveCam."""
    import time

    ns, base = streamer
    cv2 = _Cv2().install(ns)
    opened = []

    def open_camera(mode):
        opened.append(dict(mode))
        return _LiveCam(mode)
    ns['open_camera'] = open_camera
    # The largest mode is 16:9. A still for this 4:3 stream is the largest
    # 4:3 one, where a position is the same place as on the stream.
    ns['controls'].list_modes = lambda device: [
        {'width': 2560, 'height': 1440, 'fps': [30]},
        {'width': 1600, 'height': 1200, 'fps': [30, 15]},
        {'width': 640, 'height': 480, 'fps': [30]}]
    slow = cv2.imencode

    def imencode(ext, frame, params):
        # Long enough that a view change often lands while a frame made
        # with the old view is still being encoded.
        time.sleep(0.01)
        return slow(ext, frame, params)
    ns['cv2'].imencode = imencode
    _LiveCam.delivers = None
    ns['start_capture']()
    deadline = time.time() + 5
    while ns['latest_jpeg'] is None and time.time() < deadline:
        time.sleep(0.01)
    try:
        yield ns, base, opened
    finally:
        # End the thread: a mode change the camera refuses, with no way back.
        ns['open_camera'] = lambda mode: None
        ns['request_mode']({'width': 800, 'height': 600, 'fps': 30})
        time.sleep(0.2)


def test_a_snapshot_right_after_a_zoom_shows_the_zoom(live_streamer):
    _ns, base, _opened = live_streamer
    for _ in range(15):
        _post(base + '/api/view/set', {'zoom': 4})
        # 4x is the frame cut and scaled back up: only that goes through resize.
        assert json.loads(_still(base + '/snapshot')[2])['value'] == _Cv2.RESIZED
        _post(base + '/api/view/set', {'reset': True})
        assert json.loads(_still(base + '/snapshot')[2])['value'] == 50


def test_the_picture_size_follows_a_quarter_turn_at_once(live_streamer):
    ns, base, _opened = live_streamer
    ns['cv2'].ROTATE_90_CLOCKWISE, ns['cv2'].ROTATE_180 = 1, 2
    ns['cv2'].ROTATE_90_COUNTERCLOCKWISE = 3
    ns['cv2'].rotate = lambda img, code: np.ascontiguousarray(np.rot90(img, -code))
    status, body = _post(base + '/api/view/set', {'rotate': 90})
    # Answered before any frame is turned: the size is already the new one.
    assert status == 200 and (body['width'], body['height']) == (480, 640)
    _status, frame, _body = _still(base + '/snapshot')
    assert (frame['width'], frame['height']) == (480, 640)


def test_a_snapshot_is_described_by_the_view_it_was_made_with(live_streamer):
    import threading

    ns, base, _opened = live_streamer
    ns['cv2'].ROTATE_90_CLOCKWISE, ns['cv2'].ROTATE_180 = 1, 2
    ns['cv2'].ROTATE_90_COUNTERCLOCKWISE = 3
    ns['cv2'].rotate = lambda img, code: np.ascontiguousarray(np.rot90(img, -code))
    stop = threading.Event()

    def turn():
        quarter = 0
        while not stop.is_set():
            quarter = 90 - quarter
            _post(base + '/api/view/set', {'rotate': quarter})
    turner = threading.Thread(target=turn)
    turner.start()
    try:
        for _ in range(40):
            _status, frame, body = _still(base + '/snapshot')
            encoded = json.loads(body)
            # The picture is upright or on its side as the turns go on; the
            # description is always of the JPEG that came with it.
            assert (frame['width'], frame['height']) == (encoded['width'], encoded['height'])
    finally:
        stop.set()
        turner.join()


def test_the_frame_rate_is_not_measured_across_a_still(streamer):
    ns, _base = streamer
    import time
    ns['current_fps'], ns['frame_count'], ns['fps_start_time'] = 30.0, 29, time.time() - 3.0
    ns['restart_fps_count']()
    ns['update_fps']()
    ns['last_frame_at'] = time.time()      # the frame just counted
    # One more frame would have closed a 30-frame count that held the
    # 3 s the capture stood still, and reported 10 fps.
    assert ns['get_fps']() == 30.0


def test_stills_asked_for_together_share_one_capture(live_streamer):
    import queue
    import threading

    ns, base, opened = live_streamer
    big = {'width': 1600, 'height': 1200, 'fps': 15}
    # Both in the queue before the capture thread looks at it again.
    jobs = [dict(mode=big, answer=queue.Queue(maxsize=1), given_up=threading.Event())
            for _ in range(2)]
    with ns['frame_condition']:
        for job in jobs:
            ns['still_jobs'].put(job)
    first, second = (job['answer'].get(timeout=5) for job in jobs)
    assert first[0].shape[:2] == (1200, 1600) and first[1] is None
    assert second[0] is first[0]
    assert opened.count(big) == 1


def test_a_snapshot_after_a_full_resolution_still_is_a_frame_from_after_it(live_streamer):
    import time

    ns, base, _opened = live_streamer
    real = ns['take_still']

    def slow(cap, mode, still_mode):
        time.sleep(0.6)     # a camera takes seconds, and the stream has no frame meanwhile
        return real(cap, mode, still_mode)
    ns['take_still'] = slow
    assert _still(base + '/snapshot?full_res=1')[0] == 200
    _status, frame, _body = _still(base + '/snapshot')
    # The frame the still left in the buffer is 0.6 s old or more.
    assert frame['age'] < 0.3


def test_api_info_says_whether_the_camera_is_open(streamer):
    # Nobody has asked for a frame, so the camera is not open: no frame yet
    # is not a fault.
    _ns, base = streamer
    info = json.loads(_get(base + '/api/info')[2])
    assert info['capturing'] is False and info['frame_age'] is None


def test_a_capture_thread_that_ended_is_started_again_by_the_next_request(live_streamer):
    import time

    ns, base, opened = live_streamer
    works = ns['open_camera']
    assert json.loads(_get(base + '/api/info')[2])['capturing'] is True
    # A mode change the camera refuses, with no way back: the thread ends.
    ns['open_camera'] = lambda mode: None
    ns['request_mode']({'width': 800, 'height': 600, 'fps': 30})
    deadline = time.time() + 5
    while ns['capture_started'] and time.time() < deadline:
        time.sleep(0.01)
    assert ns['capture_started'] is False
    assert json.loads(_get(base + '/api/info')[2])['capturing'] is False
    # The camera is back: a request for a frame gets one.
    ns['open_camera'] = works
    before = len(opened)
    status, frame, _body = _still(base + '/snapshot?fresh=1')
    assert status == 200 and len(opened) == before + 1


def _end_capture(ns):
    """End the capture thread: a mode change the camera refuses, with no way back."""
    import time
    ns['open_camera'] = lambda mode: None
    ns['request_mode']({'width': 800, 'height': 600, 'fps': 30})
    deadline = time.time() + 5
    while ns['capture_started'] and time.time() < deadline:
        time.sleep(0.01)
    assert ns['capture_started'] is False


class _DyingCam(_LiveCam):
    """A _LiveCam whose reads fail from the moment it is unplugged."""

    def __init__(self, mode):
        super().__init__(mode)
        self.unplugged = False
        self.released = False

    def read(self):
        if self.unplugged:
            return False, None     # what OpenCV answers for a node that has left
        return super().read()

    def release(self):
        self.released = True


def test_a_camera_that_stops_delivering_is_let_go_and_opened_again(live_streamer):
    import time

    ns, base, _opened = live_streamer
    ns['READ_FAIL_S'] = ns['FPS_STALE_S'] = 0.2
    _end_capture(ns)
    cams = []

    def open_camera(mode):
        cams.append(_DyingCam(mode))
        return cams[-1]
    ns['open_camera'] = open_camera
    assert _still(base + '/snapshot?fresh=1')[0] == 200
    time.sleep(0.6)                    # past 30 frames: a rate is measured
    assert json.loads(_get(base + '/api/info')[2])['fps'] > 0

    cams[-1].unplugged = True
    deadline = time.time() + 5
    while ns['capture_started'] and time.time() < deadline:
        time.sleep(0.01)
    # The node is let go, so the kernel can give the camera its number back.
    assert cams[-1].released
    info = json.loads(_get(base + '/api/info')[2])
    assert info['capturing'] is False and info['fps'] == 0.0
    assert info['frame_age'] is not None   # it says when the last frame came

    # While the camera is away a snapshot is refused, not the old picture.
    ns['open_camera'] = lambda mode: None
    assert _still(base + '/snapshot')[0] == 503
    # It is back: the next request opens it again.
    ns['open_camera'] = open_camera
    assert _still(base + '/snapshot?fresh=1')[0] == 200
    assert len(cams) == 2 and ns['capture_started'] is True


def test_a_viewer_left_open_finds_the_camera_when_it_comes_back(live_streamer):
    import threading
    import urllib.request

    ns, base, opened = live_streamer
    _end_capture(ns)
    got = {}

    def watch():
        with urllib.request.urlopen(base + '/stream', timeout=15) as resp:
            got['first'] = resp.read(7)
    viewer = threading.Thread(target=watch, daemon=True)
    viewer.start()                     # the camera is away: no frame comes
    viewer.join(timeout=0.5)
    assert 'first' not in got

    def open_camera(mode):
        opened.append(dict(mode))
        return _LiveCam(mode)
    ns['open_camera'] = open_camera    # it is back; nobody else asks for a frame
    viewer.join(timeout=12)
    assert got.get('first') == b'--frame'


def test_a_camera_that_comes_back_under_another_number_is_followed(streamer):
    ns, _base = streamer
    ns['CAMERA_ADDRESS'] = 'USB0::0x046d::0x085e::C25D8A09::INSTR'
    ns['VIDEO_DEVICE'] = '/dev/video0'
    asked = []

    def resolve(address, saved):
        asked.append((address, saved))
        return '/dev/video4'
    ns['video_id'].resolve_video_device = resolve
    assert ns['find_camera']() is True
    assert ns['VIDEO_DEVICE'] == '/dev/video4'
    assert asked == [('USB0::0x046d::0x085e::C25D8A09::INSTR', '/dev/video0')]

    def gone(address, saved):
        raise ns['video_id'].VideoDeviceNotFound('not on the box')
    ns['video_id'].resolve_video_device = gone
    assert ns['find_camera']() is False
    assert ns['VIDEO_DEVICE'] == '/dev/video4'
    # No USB identity (a Mac's avfoundation:N): the device is used as it is.
    ns['CAMERA_ADDRESS'] = None
    assert ns['find_camera']() is True


def test_a_mac_camera_is_followed_by_its_unique_id_not_its_index(streamer):
    import types

    ns, _base = streamer
    brio, built_in = '0x2200000046d085e', '6C707041-05AC-0011-0008-000000000001'
    listed = [brio, built_in]
    ns['darwin_webcam'] = types.SimpleNamespace(unique_ids=lambda: list(listed))
    ns['CAMERA_UNIQUE_ID'], ns['CAMERA_ADDRESS'] = brio, None
    ns['VIDEO_DEVICE'] = 'avfoundation:0'
    assert ns['find_camera']() is True and ns['VIDEO_DEVICE'] == 'avfoundation:0'
    # Unplugged: index 0 is now the Mac's own camera, which must not be opened.
    listed[:] = [built_in]
    assert ns['find_camera']() is False
    assert ns['VIDEO_DEVICE'] == 'avfoundation:0'
    # Back, after another camera that sorts first: followed to its new index.
    listed[:] = ['0x1100000046d0825', brio, built_in]
    assert ns['find_camera']() is True and ns['VIDEO_DEVICE'] == 'avfoundation:1'

    def unreadable():
        raise RuntimeError('AVFoundation is not answering')
    ns['darwin_webcam'] = types.SimpleNamespace(unique_ids=unreadable)
    assert ns['find_camera']() is True and ns['VIDEO_DEVICE'] == 'avfoundation:1'


def test_a_mac_camera_is_not_opened_without_access(streamer, capsys):
    ns, base = streamer
    asked = []

    def cv2_open(*args):
        asked.append(args)
        raise AssertionError("opened without access")
    ns['cv2'].VideoCapture = cv2_open
    ns['camera_access'] = 'denied'
    ns['camera_access_status'] = lambda: 'denied'
    assert ns['open_camera']({'width': 640, 'height': 480, 'fps': 30}) is None
    assert 'Privacy & Security > Camera' in capsys.readouterr().err
    ns['camera_access_status'] = lambda: 'waiting'
    assert ns['open_camera']({'width': 640, 'height': 480, 'fps': 30}) is None
    assert 'answer the dialog' in capsys.readouterr().err
    assert json.loads(_get(base + '/api/info')[2])['camera_access'] == 'waiting'
    # Allowed in System Settings while the stream runs: used at once.
    ns['camera_access_status'] = lambda: 'granted'
    assert ns['camera_access_problem']() is None
    assert asked == []


def test_a_linux_stream_asks_nobody_for_access(streamer):
    ns, base = streamer
    assert ns['camera_access'] is None and ns['camera_access_problem']() is None
    assert json.loads(_get(base + '/api/info')[2])['camera_access'] is None


def test_the_rate_is_zero_once_frames_stop(streamer):
    import time

    ns, _base = streamer
    ns['current_fps'] = 29.8
    ns['last_frame_at'] = time.time()
    assert ns['get_fps']() == 29.8
    ns['last_frame_at'] = time.time() - ns['FPS_STALE_S'] - 1
    assert ns['get_fps']() == 0.0
    ns['last_frame_at'] = None
    assert ns['get_fps']() == 0.0


def test_a_fresh_snapshot_is_two_frames_on(live_streamer):
    _ns, base, _opened = live_streamer
    before = json.loads(_get(base + '/api/view')[2])['seq']
    _status, frame, _body = _still(base + '/snapshot?fresh=1')
    assert frame['seq'] >= before + 2
    assert 0 <= frame['age'] < 1


def test_a_full_resolution_still_leaves_the_stream_in_its_own_mode(live_streamer):
    ns, base, opened = live_streamer
    status, frame, body = _still(base + '/snapshot?full_res=1&region=0.5,0.5,1,1')
    assert status == 200
    # A quarter of the 1600x1200 frame, not of the 640x480 stream.
    assert json.loads(body) == {'height': 600, 'width': 800, 'value': 50}
    assert frame['source'] == {'width': 1600, 'height': 1200} and frame['seq'] is None
    small = {'width': 640, 'height': 480, 'fps': 30}
    # Reopened in the stream's mode until it delivers: once here.
    assert opened == [small, {'width': 1600, 'height': 1200, 'fps': 15}, small]
    assert ns['get_mode']() == (small, None)
    # The stream goes on.
    assert _still(base + '/snapshot?fresh=1')[1]['source'] == {'width': 640, 'height': 480}


def test_a_full_resolution_still_the_camera_refuses_is_a_503_and_the_stream_goes_on(live_streamer):
    _ns, base, _opened = live_streamer
    _LiveCam.delivers = {'width': 640, 'height': 480, 'fps': 30}
    status, _frame, body = _still(base + '/snapshot?full_res=1')
    assert status == 503
    assert body.decode() == 'The camera would not deliver a still at 1600x1200 at 15 fps.'
    assert _still(base + '/snapshot?fresh=1')[0] == 200


# ---------- recordings ----------

@pytest.fixture
def video_files(tmp_path, monkeypatch):
    """The folder the streamer's temporary video files are made in."""
    import tempfile
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    return lambda: list(tmp_path.glob('webcam_record_*'))


def test_a_recording_is_the_streams_frames_at_the_rate_asked_for(live_streamer, video_files):
    _ns, base, _opened = live_streamer
    status, described, body = _video(base + '/record?duration=0.5&fps=20')
    assert status == 200
    # The stand-in camera is faster than the video, unless this machine is busy.
    assert 1 <= described.pop('camera_frames') <= 10
    assert described.pop('stalled_s') >= 0
    assert described == {'width': 640, 'height': 480, 'fps': 20.0, 'frames': 10,
                         'duration_s': 0.5, 'truncated': None, 'codec': 'mp4v'}
    assert json.loads(body) == {'codec': 'mp4v', 'fps': 20.0, 'size': [640, 480],
                                'values': [50] * 10}
    assert video_files() == []          # the file OpenCV wrote is gone
    assert _get(base + '/record/cam1?duration=0.5&fps=10')[:2] == (200, 'video/mp4')


def test_a_streamer_removes_the_files_an_earlier_one_on_its_port_left(
        streamer, tmp_path, monkeypatch):
    import tempfile
    ns, _base = streamer
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    # What streamers stopped mid-recording left: one on this port, one on another.
    mine, other = (tmp_path / f'webcam_record_{port}_k3x9.mp4' for port in (58087, 58088))
    mine.write_bytes(b'part of a video')
    other.write_bytes(b'part of a video')
    ns['remove_stale_recordings']()
    assert not mine.exists()
    assert other.exists()               # that port's streamer may be recording now


def test_a_recording_shows_the_view_of_the_stream(live_streamer, video_files):
    _ns, base, _opened = live_streamer
    _post(base + '/api/view/set', {'zoom': 4})
    _status, _described, body = _video(base + '/record?duration=0.5&fps=10')
    # 4x is the frame cut and scaled back up: only that goes through resize.
    assert set(json.loads(body)['values']) == {_Cv2.RESIZED}


def test_a_recording_of_a_large_stream_is_640_pixels_unless_more_is_asked_for(
        live_streamer, video_files):
    import time
    ns, base, _opened = live_streamer
    ns['request_mode']({'width': 1600, 'height': 1200, 'fps': 30})
    deadline = time.time() + 5
    while ns['frame_width'] != 1600 and time.time() < deadline:
        time.sleep(0.01)
    _status, described, _body = _video(base + '/record?duration=0.5&fps=10')
    assert (described['width'], described['height']) == (640, 480)
    _status, described, _body = _video(base + '/record?duration=0.5&fps=10&max_size=1600')
    assert (described['width'], described['height']) == (1600, 1200)


def test_a_recording_does_not_start_from_the_frame_of_a_camera_that_stopped(
        live_streamer, video_files, monkeypatch):
    ns, base, _opened = live_streamer
    monkeypatch.setattr(_LiveCam, 'read', lambda self: (False, None))
    ns['wait_for_frame'].__defaults__ = (False, 0.3)
    # The buffer still holds the last frame, and a snapshot sends it.
    assert _still(base + '/snapshot')[0] == 200
    status, _described, body = _video(base + '/record?duration=0.5')
    assert (status, body) == (503, b'No frame available')
    assert video_files() == []


def test_a_recording_that_names_no_rate_is_at_the_stream_modes(live_streamer, video_files):
    _ns, base, _opened = live_streamer
    _status, described, _body = _video(base + '/record?duration=0.5')
    assert (described['fps'], described['frames']) == (30, 15)
    assert (described['width'], described['height']) == (640, 480)


def test_a_recording_is_scaled_down_to_max_size(live_streamer, video_files):
    _ns, base, _opened = live_streamer
    _status, described, body = _video(base + '/record?duration=0.5&fps=10&max_size=320')
    assert (described['width'], described['height']) == (320, 240)
    video = json.loads(body)
    assert video['size'] == [320, 240] and set(video['values']) == {_Cv2.RESIZED}


def test_one_recording_runs_at_a_time(live_streamer, video_files):
    import threading
    import time
    ns, base, _opened = live_streamer
    first = []
    thread = threading.Thread(
        target=lambda: first.append(_video(base + '/record?duration=1&fps=10')))
    thread.start()
    deadline = time.time() + 5
    while not ns['record_lock'].locked() and time.time() < deadline:
        time.sleep(0.01)
    status, _described, body = _video(base + '/record?duration=0.5&fps=10')
    assert status == 409 and body == b'A recording of this stream is already running.'
    thread.join()
    assert first[0][0] == 200 and len(json.loads(first[0][2])['values']) == 10
    # Free again once the first is over.
    assert _video(base + '/record?duration=0.5&fps=10')[0] == 200


@pytest.mark.parametrize('query,says', [
    ('', 'duration is required'),
    ('duration=0.1', 'duration must be from 0.5 to 60 seconds'),
    ('duration=5&fps=0', 'fps must be from 1 to 60'),
    ('duration=5&max_size=8', 'max_size must be'),
])
def test_a_recording_that_cannot_be_made_is_a_400_that_says_why(streamer, query, says):
    ns, base = streamer
    status, _described, body = _video(base + '/record?' + query)
    assert status == 400 and says in body.decode()
    assert ns['capture_started'] is False       # the camera is not opened for it


def test_a_recording_with_no_frame_to_record_is_a_503(streamer, video_files):
    ns, base = streamer
    _Cv2().install(ns)
    ns['open_camera'] = lambda mode: None
    ns['wait_for_frame'].__defaults__ = (False, 0.3)
    for _ in range(2):          # the second is not refused as one already running
        status, _described, body = _video(base + '/record?duration=0.5')
        assert (status, body) == (503, b'No frame available')
    assert video_files() == []


def test_a_video_opencv_cannot_write_is_a_503_that_says_why(live_streamer, video_files):
    ns, base, _opened = live_streamer

    class Refused(_Video):
        def isOpened(self):
            return False

        def release(self):
            pass
    ns['cv2'].VideoWriter = Refused
    status, _described, body = _video(base + '/record?duration=0.5')
    assert (status, body) == (503, b'OpenCV could not open an MPEG-4 video file to write.')
    assert video_files() == []
