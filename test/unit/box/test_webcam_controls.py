# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for box/lager/automation/webcam/controls.py: the camera modes and
controls read from v4l2-ctl, the pan, zoom and orientation the streamer
applies to each frame, one-step view requests, the stills cut from a frame
(their options, coordinate grid and rendering), and recordings (their
options, frame size and timing).

The module is loaded from its file, as the streamer loads it, so nothing
from the lager package is imported. v4l2-ctl is replaced by canned output
taken from the shapes real UVC cameras print.
"""

import importlib.util
import subprocess
from pathlib import Path

import numpy as np
import pytest

_CONTROLS = (Path(__file__).resolve().parents[3] / 'box' / 'lager' / 'automation'
             / 'webcam' / 'controls.py')

FORMATS = """ioctl: VIDIOC_ENUM_FMT
\tType: Video Capture

\t[0]: 'YUYV' (YUYV 4:2:2)
\t\tSize: Discrete 640x480
\t\t\tInterval: Discrete 0.033s (30.000 fps)
\t\tSize: Discrete 1920x1080
\t\t\tInterval: Discrete 0.200s (5.000 fps)
\t[1]: 'MJPG' (Motion-JPEG, compressed)
\t\tSize: Discrete 640x480
\t\t\tInterval: Discrete 0.033s (30.000 fps)
\t\t\tInterval: Discrete 0.067s (15.000 fps)
\t\tSize: Discrete 1920x1080
\t\t\tInterval: Discrete 0.033s (30.000 fps)
\t\t\tInterval: Discrete 0.040s (25.000 fps)
\t\tSize: Discrete 1280x720
\t\t\tInterval: Discrete 0.017s (60.000 fps)
\t\t\tInterval: Discrete 0.033s (29.970 fps)
"""

CONTROLS_NEW = """
User Controls

                     brightness 0x00980900 (int)    : min=0 max=255 step=1 default=128 value=128
                           gain 0x00980913 (int)    : min=0 max=255 step=1 default=0 value=12

Camera Controls

                  auto_exposure 0x009a0901 (menu)   : min=0 max=3 default=3 value=3 (Aperture Priority Mode)
         exposure_time_absolute 0x009a0902 (int)    : min=3 max=2047 step=1 default=250 value=250 flags=inactive
"""

CONTROLS_OLD = """
                  exposure_auto 0x009a0901 (menu)   : min=0 max=3 default=3 value=1
              exposure_absolute 0x009a0902 (int)    : min=3 max=2047 step=1 default=250 value=400
"""


@pytest.fixture(scope='module')
def ctl():
    spec = importlib.util.spec_from_file_location('webcam_controls_under_test', _CONTROLS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeV4l2:
    """Answers v4l2-ctl as a camera would, and records every -c it is sent."""

    def __init__(self, formats='', controls='', fail_set=False):
        self.formats, self.controls, self.fail_set = formats, controls, fail_set
        self.sets = []

    def __call__(self, args, **_kwargs):
        if '--list-formats-ext' in args:
            out = self.formats
        elif '--list-ctrls' in args or '--list-ctrls-menus' in args:
            out = self.controls
        else:
            self.sets.append(args[args.index('-c') + 1])
            return subprocess.CompletedProcess(args, 1 if self.fail_set else 0, '', '')
        return subprocess.CompletedProcess(args, 0, out, '')


# ---------- modes ----------

def test_only_mjpeg_modes_are_offered_largest_first(ctl):
    assert ctl.parse_modes(FORMATS) == [
        {'width': 1920, 'height': 1080, 'fps': [30, 25]},
        {'width': 1280, 'height': 720, 'fps': [60, 29.97]},
        {'width': 640, 'height': 480, 'fps': [30, 15]},
    ]


def test_no_v4l2_ctl_means_no_modes(ctl):
    def missing(*_a, **_k):
        raise FileNotFoundError('v4l2-ctl')
    assert ctl.list_modes('/dev/video0', run=missing) == []


def test_a_mode_must_be_one_the_camera_lists(ctl):
    modes = ctl.parse_modes(FORMATS)
    assert ctl.valid_mode(modes, 1920, 1080, 25)
    assert not ctl.valid_mode(modes, 1920, 1080, 60)
    assert not ctl.valid_mode(modes, 3840, 2160, 30)
    # A camera that lists nothing cannot be checked; the capture loop is.
    assert ctl.valid_mode([], 3840, 2160, 30)


# ---------- controls ----------

def test_controls_are_parsed_with_their_flags(ctl):
    parsed = ctl.parse_controls(CONTROLS_NEW)
    assert parsed['gain'] == {'type': 'int', 'inactive': False, 'min': 0, 'max': 255,
                              'step': 1, 'default': 0, 'value': 12}
    assert parsed['exposure_time_absolute']['inactive'] is True
    assert parsed['auto_exposure']['value'] == 3


@pytest.mark.parametrize('text,auto,value', [(CONTROLS_NEW, True, 250), (CONTROLS_OLD, False, 400)])
def test_exposure_is_found_under_either_kernel_name(ctl, text, auto, value):
    described = ctl.describe_controls('/dev/video0', run=FakeV4l2(controls=text))
    assert described['exposure']['auto'] is auto
    assert described['exposure']['value'] == value
    assert (described['exposure']['min'], described['exposure']['max']) == (3, 2047)


def test_a_camera_without_exposure_or_gain_describes_neither(ctl):
    only_brightness = CONTROLS_NEW.split('gain')[0]
    described = ctl.describe_controls('/dev/video0', run=FakeV4l2(controls=only_brightness))
    assert list(described) == ['brightness']


def test_exposure_without_an_auto_control_reports_none(ctl):
    text = CONTROLS_OLD.split('\n', 2)[2]  # drop the exposure_auto line
    described = ctl.describe_controls('/dev/video0', run=FakeV4l2(controls=text))
    assert described['exposure']['auto'] is None


def test_setting_uses_the_cameras_own_name_and_clamps(ctl):
    v4l2 = FakeV4l2(controls=CONTROLS_OLD)
    assert ctl.set_control('/dev/video0', 'exposure', 99999, run=v4l2)
    assert ctl.set_control('/dev/video0', 'exposure_auto', False, run=v4l2)
    assert ctl.set_control('/dev/video0', 'exposure_auto', True, run=v4l2)
    assert v4l2.sets == ['exposure_absolute=2047', 'exposure_auto=1', 'exposure_auto=3']


@pytest.mark.parametrize('logical,value', [
    ('tilt', 10),             # not one of the settable controls
    ('gain', 'loud'),         # not a number
    ('gain', None),
])
def test_unknown_or_bad_settings_are_refused_without_a_call(ctl, logical, value):
    v4l2 = FakeV4l2(controls=CONTROLS_NEW)
    assert not ctl.set_control('/dev/video0', logical, value, run=v4l2)
    assert v4l2.sets == []


def test_a_control_the_camera_lacks_is_refused(ctl):
    v4l2 = FakeV4l2(controls=CONTROLS_OLD)
    assert not ctl.set_control('/dev/video0', 'gain', 10, run=v4l2)
    assert v4l2.sets == []


def test_a_camera_that_rejects_the_value_reports_false(ctl):
    v4l2 = FakeV4l2(controls=CONTROLS_NEW, fail_set=True)
    assert not ctl.set_control('/dev/video0', 'gain', 10, run=v4l2)


# ---------- view ----------

def test_merge_view_keeps_only_valid_fields(ctl):
    view = ctl.merge_view(None, {'pan_x': 2, 'pan_y': 'x', 'rotate': 45, 'flip_h': 'yes', 'flip_v': True})
    assert view == {'pan_x': 1.0, 'pan_y': 0.5, 'rotate': 0, 'flip_h': False, 'flip_v': True}
    assert ctl.merge_view(view, {'rotate': 270})['rotate'] == 270
    assert ctl.merge_view(view, {})['flip_v'] is True


@pytest.mark.parametrize('zoom,pan,expected', [
    (1.0, (0.9, 0.1), (0.5, 0.5)),     # nothing to pan at 1x
    (2.0, (0.1, 0.9), (0.25, 0.75)),   # a half-size region stops at the edge
    (4.0, (0.3, 0.6), (0.3, 0.6)),     # inside the limits it is kept
])
def test_pan_stays_inside_the_picture(ctl, zoom, pan, expected):
    assert ctl.clamp_pan(zoom, *pan) == pytest.approx(expected)


def test_crop_box_follows_the_pan(ctl):
    assert ctl.crop_box(640, 480, 1.0, 0.1, 0.1) == (0, 0, 640, 480)
    assert ctl.crop_box(640, 480, 2.0, 0.5, 0.5) == (160, 120, 480, 360)
    assert ctl.crop_box(640, 480, 2.0, 0.0, 1.0) == (0, 240, 320, 480)
    x1, y1, x2, y2 = ctl.crop_box(641, 479, 3.0, 0.77, 0.21)
    assert 0 <= x1 < x2 <= 641 and 0 <= y1 < y2 <= 479


def test_orient_turns_clockwise_then_mirrors(ctl):
    # A 2x3 frame whose pixels are numbered row by row.
    frame = np.arange(6).reshape(2, 3)
    assert ctl.orient(frame, 0, False, False).tolist() == [[0, 1, 2], [3, 4, 5]]
    assert ctl.orient(frame, 90, False, False).tolist() == [[3, 0], [4, 1], [5, 2]]
    assert ctl.orient(frame, 180, False, False).tolist() == [[5, 4, 3], [2, 1, 0]]
    assert ctl.orient(frame, 270, False, False).tolist() == [[2, 5], [1, 4], [0, 3]]
    assert ctl.orient(frame, 0, True, False).tolist() == [[2, 1, 0], [5, 4, 3]]
    assert ctl.orient(frame, 0, False, True).tolist() == [[3, 4, 5], [0, 1, 2]]
    # Mirrored after the turn, so left-right is the viewer's left-right.
    assert ctl.orient(frame, 90, True, False).tolist() == [[0, 3], [1, 4], [2, 5]]


def test_orient_keeps_colour_channels(ctl):
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    turned = ctl.orient(frame, 90, False, False)
    assert turned.shape == (640, 480, 3)
    assert turned.flags['C_CONTIGUOUS']


@pytest.mark.parametrize('rotate', [0, 90, 180, 270])
@pytest.mark.parametrize('flip_h,flip_v', [(False, False), (True, False), (False, True), (True, True)])
def test_cv2_and_numpy_orient_alike(ctl, rotate, flip_h, flip_v):
    cv2 = pytest.importorskip('cv2')
    frame = np.arange(4 * 6 * 3, dtype=np.uint8).reshape(4, 6, 3)
    fast = ctl.orient(frame, rotate, flip_h, flip_v, cv2=cv2)
    plain = ctl.orient(frame, rotate, flip_h, flip_v)
    assert np.array_equal(fast, plain)


# ---------- a global-shutter camera, as v4l2-ctl prints it ----------
#
# Captured from an ELP Global Shutter camera (AR0234, 32e4:0234) on kernel
# 7.0, with its controls locked for LED work. Every numeric line carries
# flags=0x00001000, a bit newer than the installed v4l2-ctl can name.

GLOBAL_SHUTTER_CTRLS = """
User Controls

                     brightness 0x00980900 (int)    : min=-64 max=64 step=1 default=0 value=0 flags=0x00001000
                       contrast 0x00980901 (int)    : min=0 max=95 step=1 default=0 value=32 flags=0x00001000
                     saturation 0x00980902 (int)    : min=0 max=255 step=1 default=56 value=56 flags=0x00001000
                            hue 0x00980903 (int)    : min=-2000 max=2000 step=1 default=0 value=0 flags=0x00001000
        white_balance_automatic 0x0098090c (bool)   : default=1 value=0
                          gamma 0x00980910 (int)    : min=64 max=300 step=1 default=110 value=100 flags=0x00001000
                           gain 0x00980913 (int)    : min=0 max=1023 step=1 default=0 value=0 flags=0x00001000
           power_line_frequency 0x00980918 (menu)   : min=0 max=2 default=1 value=2 (60 Hz)
                0: Disabled
                1: 50 Hz
                2: 60 Hz
      white_balance_temperature 0x0098091a (int)    : min=2800 max=6500 step=1 default=4600 value=4600 flags=0x00001000
                      sharpness 0x0098091b (int)    : min=0 max=7 step=1 default=0 value=0 flags=0x00001000
         backlight_compensation 0x0098091c (int)    : min=36 max=160 step=1 default=54 value=36 flags=0x00001000

Camera Controls

                  auto_exposure 0x009a0901 (menu)   : min=0 max=3 default=3 value=1 (Manual Mode)
                1: Manual Mode
                3: Aperture Priority Mode
         exposure_time_absolute 0x009a0902 (int)    : min=1 max=10000 step=1 default=156 value=312 flags=0x00001000
                   pan_absolute 0x009a0908 (int)    : min=-648000 max=648000 step=3600 default=0 value=0 flags=0x00001000
                  tilt_absolute 0x009a0909 (int)    : min=-648000 max=648000 step=3600 default=0 value=0 flags=0x00001000
                 focus_absolute 0x009a090a (int)    : min=0 max=1023 step=1 default=0 value=383 flags=0x00001000
     focus_automatic_continuous 0x009a090c (bool)   : default=1 value=0
                  zoom_absolute 0x009a090d (int)    : min=0 max=60 step=1 default=0 value=0 flags=0x00001000
"""

# Every MJPEG size at 90 down to 5 fps; YUYV only as fast as USB 2.0 allows.
# 1920x1200 is listed after 1920x1080, as the camera lists it.
_SIZES = ['1920x1080', '1920x1200', '1600x1200', '1280x960', '1280x720',
          '1024x768', '960x720', '800x600', '640x480', '320x240']
_MJPG_RATES = [90, 60, 30, 25, 20, 15, 10, 5]
_YUYV_RATES = {'1920x1080': [5], '1920x1200': [5], '1600x1200': [5], '1280x960': [5],
               '1280x720': [10, 5], '1024x768': [10, 5], '960x720': [15, 10, 5],
               '800x600': [20, 15, 10, 5], '640x480': [30, 25, 20, 15, 10, 5],
               '320x240': _MJPG_RATES}


def _format_block(index, fourcc, label, rates_for):
    lines = [f"\t[{index}]: '{fourcc}' ({label})"]
    for size in _SIZES:
        lines.append(f'\t\tSize: Discrete {size}')
        for fps in rates_for(size):
            lines.append(f'\t\t\tInterval: Discrete {1 / fps:.3f}s ({fps:.3f} fps)')
    return '\n'.join(lines)


GLOBAL_SHUTTER_FORMATS = '\n'.join([
    'ioctl: VIDIOC_ENUM_FMT', '\tType: Video Capture', '',
    _format_block(0, 'MJPG', 'Motion-JPEG, compressed', lambda size: _MJPG_RATES),
    '',
    _format_block(1, 'YUYV', 'YUYV 4:2:2', lambda size: _YUYV_RATES[size]),
    '',
])


def test_global_shutter_modes_are_mjpeg_only_and_sorted_by_area(ctl):
    modes = ctl.parse_modes(GLOBAL_SHUTTER_FORMATS)
    sizes = [(m['width'], m['height']) for m in modes]
    # By area, not by the order the camera lists them in.
    assert sizes[:3] == [(1920, 1200), (1920, 1080), (1600, 1200)]
    assert sizes[-1] == (320, 240) and len(sizes) == 10
    # Every size at every MJPEG rate, fastest first: no YUYV-only limit leaks in.
    assert all(m['fps'] == _MJPG_RATES for m in modes)
    assert ctl.valid_mode(modes, 1920, 1080, 90)
    assert not ctl.valid_mode(modes, 1920, 1080, 120)


def test_a_flag_v4l2_ctl_cannot_name_is_not_inactive(ctl):
    parsed = ctl.parse_controls(GLOBAL_SHUTTER_CTRLS)
    assert parsed['brightness']['inactive'] is False
    assert (parsed['brightness']['min'], parsed['brightness']['max']) == (-64, 64)
    assert parsed['focus_absolute']['value'] == 383


def test_menu_items_are_kept_with_their_control(ctl):
    parsed = ctl.parse_controls(GLOBAL_SHUTTER_CTRLS)
    assert parsed['power_line_frequency']['menu'] == {0: 'Disabled', 1: '50 Hz', 2: '60 Hz'}
    assert parsed['power_line_frequency']['value'] == 2
    assert parsed['auto_exposure']['menu'] == {1: 'Manual Mode', 3: 'Aperture Priority Mode'}
    # An item line belongs to the menu above it, never to the next control.
    assert 'menu' not in parsed['white_balance_temperature']
    assert 'menu' not in parsed['exposure_time_absolute']


def test_global_shutter_controls_are_described_in_their_own_ranges(ctl):
    described = ctl.describe_controls('/dev/video0', run=FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS))
    assert set(described) == {
        'exposure', 'gain', 'white_balance_temperature', 'focus', 'brightness', 'contrast',
        'saturation', 'hue', 'gamma', 'sharpness', 'backlight_compensation',
        'power_line_frequency'}
    assert described['brightness'] == {'value': 0, 'min': -64, 'max': 64, 'default': 0, 'step': 1}
    assert described['focus'] == {'value': 383, 'min': 0, 'max': 1023, 'default': 0,
                                  'step': 1, 'auto': False}
    assert described['exposure']['auto'] is False and described['exposure']['value'] == 312
    assert described['white_balance_temperature']['auto'] is False
    assert described['power_line_frequency']['options'] == [
        {'value': 0, 'label': 'Disabled'}, {'value': 1, 'label': '50 Hz'},
        {'value': 2, 'label': '60 Hz'}]
    # Pan, tilt and zoom are the camera's, not lager's to set.
    assert 'pan_absolute' not in described and 'zoom' not in described


def test_values_are_read_with_switches_as_bools(ctl):
    values = ctl.read_values('/dev/video0', run=FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS))
    assert values['exposure_auto'] is False
    assert values['white_balance_auto'] is False
    assert values['focus_auto'] is False
    assert (values['focus'], values['exposure'], values['backlight_compensation']) == (383, 312, 36)


@pytest.mark.parametrize('logical,value,written', [
    ('brightness', 128, 'brightness=64'),           # clamped to -64..64, not 0..255
    ('brightness', -100, 'brightness=-64'),
    ('focus', 383, 'focus_absolute=383'),           # beyond the old 0..255 limit
    ('focus', 5000, 'focus_absolute=1023'),
    ('gamma', 10, 'gamma=64'),
    ('white_balance_auto', False, 'white_balance_automatic=0'),
    ('white_balance_auto', True, 'white_balance_automatic=1'),
    ('focus_auto', True, 'focus_automatic_continuous=1'),
    ('power_line_frequency', 1, 'power_line_frequency=1'),
])
def test_each_control_is_written_in_the_cameras_range(ctl, logical, value, written):
    v4l2 = FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS)
    assert ctl.set_control('/dev/video0', logical, value, run=v4l2)
    assert v4l2.sets == [written]


@pytest.mark.parametrize('value', [3, -1, 'off', True])
def test_a_menu_value_the_camera_does_not_list_is_refused(ctl, value):
    v4l2 = FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS)
    assert not ctl.set_control('/dev/video0', 'power_line_frequency', value, run=v4l2)
    assert v4l2.sets == []


def test_values_are_saved_as_the_camera_keeps_them(ctl):
    parsed = ctl.parse_controls(GLOBAL_SHUTTER_CTRLS)
    assert ctl.as_saved(parsed, {
        'brightness': 128, 'contrast': -100, 'focus': 2000, 'gamma': '120',
        'focus_auto': 0, 'white_balance_auto': 1, 'exposure_auto': False,
    }) == {'brightness': 64, 'contrast': 0, 'focus': 1023, 'gamma': 120,
           'focus_auto': False, 'white_balance_auto': True, 'exposure_auto': False}
    # Zero is a value, not a missing one.
    assert ctl.as_saved(parsed, {'brightness': 0}) == {'brightness': 0}


def test_a_value_the_camera_would_refuse_is_not_saved(ctl):
    parsed = ctl.parse_controls(GLOBAL_SHUTTER_CTRLS)
    assert ctl.as_saved(parsed, {'power_line_frequency': 3, 'tilt': 1,
                                 'brightness': 'bright'}) == {}
    # Nor a control this camera does not have.
    assert ctl.as_saved(ctl.parse_controls(CONTROLS_OLD), {'gain': 3}) == {}


def test_saved_controls_are_written_switches_first(ctl):
    v4l2 = FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS)
    taken = ctl.apply_controls('/dev/video0', {
        'focus': 383, 'gain': 0, 'white_balance_temperature': 4600,
        'focus_auto': False, 'exposure': 312, 'exposure_auto': False,
        'white_balance_auto': False, 'not_a_control': 1}, run=v4l2)
    assert v4l2.sets[:3] == ['auto_exposure=1', 'white_balance_automatic=0',
                             'focus_automatic_continuous=0']
    assert set(v4l2.sets[3:]) == {'exposure_time_absolute=312', 'gain=0',
                                  'white_balance_temperature=4600', 'focus_absolute=383'}
    assert 'not_a_control' not in taken and all(taken.values())


def test_a_value_its_switch_hands_to_the_camera_is_not_written(ctl):
    v4l2 = FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS)
    ctl.apply_controls('/dev/video0', {'focus_auto': True, 'focus': 383,
                                       'brightness': 0}, run=v4l2)
    assert v4l2.sets == ['focus_automatic_continuous=1', 'brightness=0']


def test_nothing_saved_writes_nothing(ctl):
    v4l2 = FakeV4l2(controls=GLOBAL_SHUTTER_CTRLS)
    assert ctl.apply_controls('/dev/video0', {}, run=v4l2) == {}
    assert v4l2.sets == []


def test_a_lock_keeps_every_value_and_turns_every_auto_off(ctl):
    parsed = ctl.parse_controls(CONTROLS_NEW)   # auto exposure on
    assert ctl.lock_values(parsed) == {'exposure_auto': False, 'exposure': 250,
                                       'gain': 12, 'brightness': 128}
    locked = ctl.lock_values(ctl.parse_controls(GLOBAL_SHUTTER_CTRLS), {'focus': 332})
    assert locked['focus'] == 332 and locked['focus_auto'] is False
    assert locked['white_balance_temperature'] == 4600 and locked['power_line_frequency'] == 2
    # A control the camera lacks is not added by an override.
    assert 'gain' not in ctl.lock_values(ctl.parse_controls(CONTROLS_OLD), {'gain': 3})
    with pytest.raises(ValueError, match='zoom'):
        ctl.lock_values(parsed, {'zoom': 2})


def test_compare_reports_what_did_not_stick(ctl):
    report, ok = ctl.compare({'focus': 383, 'gain': 0}, {'focus': 383, 'gain': 0})
    assert ok and report['focus'] == {'wanted': 383, 'actual': 383}
    report, ok = ctl.compare({'brightness': 128}, {'brightness': 64})
    assert not ok and report['brightness'] == {'wanted': 128, 'actual': 64}


# ---------- one-step view requests ----------

def test_largest_mode_is_the_biggest_size_at_its_slowest_rate(ctl):
    modes = ctl.parse_modes(FORMATS)
    assert ctl.largest_mode(modes) == {'width': 1920, 'height': 1080, 'fps': 25}
    assert ctl.largest_mode([]) is None


def test_largest_mode_like_another_keeps_its_shape(ctl):
    # 1920x1080 and 1280x720 are 16:9, 640x480 is 4:3.
    modes = ctl.parse_modes(FORMATS)
    wide = {'width': 1280, 'height': 720, 'fps': 60}
    assert ctl.largest_mode(modes, like=wide) == {'width': 1920, 'height': 1080, 'fps': 25}
    narrow = {'width': 640, 'height': 480, 'fps': 30}
    assert ctl.largest_mode(modes, like=narrow) == {'width': 640, 'height': 480, 'fps': 15}
    assert ctl.largest_mode(modes, like={'width': 500, 'height': 500, 'fps': 30}) is None


def test_view_region_is_what_a_zoom_and_pan_show(ctl):
    assert ctl.view_region(1.0, 0.2, 0.9) == (0.0, 0.0, 1.0, 1.0)
    assert ctl.view_region(4.0, 0.59, 0.41) == pytest.approx((0.465, 0.285, 0.715, 0.535))
    # Too near the edge for the zoom: the region stops at the edge.
    assert ctl.view_region(4.0, 0.99, 0.0) == pytest.approx((0.75, 0.0, 1.0, 0.25))


@pytest.mark.parametrize('rotate', [0, 90, 180, 270])
@pytest.mark.parametrize('flip_h,flip_v', [(False, False), (True, False), (False, True), (True, True)])
def test_a_point_is_followed_through_the_orientation(ctl, rotate, flip_h, flip_v):
    # One marked pixel in a 4x6 frame, found again after orient() moved it.
    frame = np.zeros((4, 6), dtype=np.uint8)
    frame[1, 4] = 255
    u, v = (4 + 0.5) / 6, (1 + 0.5) / 4
    turned = ctl.orient(frame, rotate, flip_h, flip_v)
    x, y = ctl.to_oriented(u, v, rotate, flip_h, flip_v)
    height, width = turned.shape
    assert turned[int(y * height), int(x * width)] == 255
    assert ctl.to_camera(x, y, rotate, flip_h, flip_v) == pytest.approx((u, v))


def test_the_pan_follows_a_turn_and_a_flip(ctl):
    view = dict(ctl.VIEW_DEFAULTS, pan_x=0.875, pan_y=0.25)
    turned = ctl.reorient_pan(view, dict(view, rotate=90))
    assert (turned['pan_x'], turned['pan_y']) == pytest.approx((0.75, 0.875))
    back = ctl.reorient_pan(turned, dict(turned, rotate=0))
    assert (back['pan_x'], back['pan_y']) == pytest.approx((0.875, 0.25))
    flipped = ctl.reorient_pan(view, dict(view, flip_h=True))
    assert (flipped['pan_x'], flipped['pan_y']) == pytest.approx((0.125, 0.25))
    # Nothing turned: the view comes back as it was given.
    same = dict(view, pan_x=0.3)
    assert ctl.reorient_pan(view, same) is same


def test_a_region_is_four_fractions_kept_inside_the_picture(ctl):
    assert ctl.parse_region([0.5, 0.3, 0.7, 0.5]) == (0.5, 0.3, 0.7, 0.5)
    assert ctl.parse_region('0.5, 0.3,0.7,0.5') == (0.5, 0.3, 0.7, 0.5)
    assert ctl.parse_region([0.8, -0.2, 1.4, 0.5]) == (0.8, 0.0, 1.0, 0.5)
    assert ctl.parse_region(np.array([0.5, 0.25, 0.75, 0.5])) == (0.5, 0.25, 0.75, 0.5)


@pytest.mark.parametrize('bad', [
    [0.5, 0.3, 0.7], 'a,b,c,d', '0.1,0.2,0.3', None, 7,
    [0.5, 0.3, 0.5, 0.5],            # no width
    [0.7, 0.3, 0.5, 0.5],            # corners the wrong way round
    [1.2, 0.3, 1.5, 0.5],            # wholly outside
    [0.1, 0.2, float('nan'), 0.5], [0.1, 0.2, True, 0.5], [0.1, 0.2, '0.3', 0.5],
    [0.1, 0.2, 10 ** 400, 0.5],
])
def test_a_region_that_cannot_be_used_is_refused(ctl, bad):
    with pytest.raises(ValueError, match='region'):
        ctl.parse_region(bad)


def test_region_box_is_never_empty(ctl):
    assert ctl.region_box(640, 480, (0.0, 0.0, 1.0, 1.0)) == (0, 0, 640, 480)
    assert ctl.region_box(640, 480, (0.5, 0.25, 0.75, 0.5)) == (320, 120, 480, 240)
    x1, y1, x2, y2 = ctl.region_box(640, 480, (0.9999, 0.9999, 1.0, 1.0))
    assert (x2 - x1, y2 - y1) == (1, 1) and x2 <= 640 and y2 <= 480


def _plan(ctl, update, zoom=1.0, **view):
    return ctl.plan_view(zoom, dict(ctl.VIEW_DEFAULTS, **view), update)


def test_a_view_request_sets_zoom_and_center_together(ctl):
    zoom, view, clamped = _plan(ctl, {'zoom': 4, 'x': 0.59, 'y': 0.41})
    assert zoom == 4.0 and clamped == []
    assert (view['pan_x'], view['pan_y']) == pytest.approx((0.59, 0.41))


def test_a_view_request_with_nothing_in_it_changes_nothing(ctl):
    zoom, view, clamped = _plan(ctl, {}, zoom=2.5, pan_x=0.3, pan_y=0.6, rotate=180)
    assert (zoom, clamped) == (2.5, [])
    assert view == dict(ctl.VIEW_DEFAULTS, pan_x=0.3, pan_y=0.6, rotate=180)


def test_what_had_to_be_pulled_into_range_is_named(ctl):
    zoom, view, clamped = _plan(ctl, {'zoom': 10, 'x': 0.785, 'y': 0.92})
    assert zoom == 4.0
    assert (view['pan_x'], view['pan_y']) == pytest.approx((0.785, 0.875))
    assert clamped == ['zoom', 'y']
    # At 1x the whole picture is on screen, so no center but the middle fits.
    zoom, view, clamped = _plan(ctl, {'x': 0.2, 'y': 0.5})
    assert (view['pan_x'], view['pan_y'], clamped) == (0.5, 0.5, ['x'])


def test_a_request_starts_from_what_is_on_screen(ctl):
    # The viewer page keeps a pan the zoom cannot reach, for its next zoom
    # in. At 1x the whole picture is shown, so zooming in holds the middle.
    _zoom, view, clamped = _plan(ctl, {'zoom': 2}, pan_x=0.05, pan_y=0.9)
    assert (view['pan_x'], view['pan_y'], clamped) == (0.5, 0.5, [])
    # At 4x a pan of 0.05 is shown as 0.125, and zooming out starts there.
    _zoom, view, _clamped = _plan(ctl, {'zoom': 2}, zoom=4.0, pan_x=0.05, pan_y=0.5)
    assert view['pan_x'] == pytest.approx(0.25)
    # The saved pan is the one shown: nothing out of reach is kept.
    _zoom, view, _clamped = _plan(ctl, {'zoom_by': 1}, zoom=4.0, pan_x=0.05, pan_y=0.5)
    assert view['pan_x'] == pytest.approx(0.125)


def test_zoom_by_multiplies_and_a_move_is_in_screens(ctl):
    zoom, view, clamped = _plan(ctl, {'zoom_by': 2, 'dx': 0.5}, zoom=2.0)
    # Half of a quarter-wide screen to the right of the middle.
    assert zoom == 4.0 and view['pan_x'] == pytest.approx(0.625) and clamped == []
    zoom, _view, clamped = _plan(ctl, {'zoom_by': 0.1}, zoom=2.0)
    assert (zoom, clamped) == (1.0, ['zoom'])
    _zoom, view, clamped = _plan(ctl, {'dy': -5}, zoom=2.0)
    assert view['pan_y'] == pytest.approx(0.25) and clamped == ['y']


def test_a_region_request_zooms_to_show_all_of_it(ctl):
    zoom, view, clamped = _plan(ctl, {'region': [0.5, 0.3, 0.9, 0.5]})
    # 0.4 wide: 2.5x shows it whole, centered on the region's middle.
    assert zoom == pytest.approx(2.5) and clamped == []
    assert (view['pan_x'], view['pan_y']) == pytest.approx((0.7, 0.4))
    # Smaller than 4x can fill: as close as the zoom goes, and said so.
    zoom, _view, clamped = _plan(ctl, {'region': [0.5, 0.5, 0.6, 0.6]})
    assert (zoom, clamped) == (4.0, ['zoom'])


def test_reset_comes_first_and_a_turn_takes_the_pan_with_it(ctl):
    zoom, view, _clamped = _plan(ctl, {'reset': True, 'rotate': 90}, zoom=3.0, pan_x=0.8, pan_y=0.2)
    assert zoom == 1.0 and (view['pan_x'], view['pan_y']) == (0.5, 0.5) and view['rotate'] == 90
    zoom, view, _clamped = _plan(ctl, {'rotate': 90}, zoom=4.0, pan_x=0.875, pan_y=0.25)
    assert zoom == 4.0 and (view['pan_x'], view['pan_y']) == pytest.approx((0.75, 0.875))


@pytest.mark.parametrize('update,says', [
    ({'pan_x': 0.3}, 'unknown field'),          # the name /api/info reports it under
    ({'zoom': 'abc'}, 'zoom must be a number'),
    ({'zoom': None}, 'zoom must be a number'),
    ({'zoom': True}, 'zoom must be a number'),
    ({'zoom': float('nan')}, 'zoom must be a finite number'),
    ({'zoom': float('inf')}, 'zoom must be a finite number'),
    ({'zoom': 10 ** 400}, 'zoom must be a finite number'),   # too large for a float
    ({'zoom_by': 0}, 'zoom_by must be greater than 0'),
    ({'x': 'left'}, 'x must be a number'),
    ({'dy': [1]}, 'dy must be a number'),
    ({'rotate': 45}, 'rotate must be'),
    ({'rotate': '90'}, 'rotate must be'),
    ({'flip_h': 'yes'}, 'flip_h must be true or false'),
    ({'reset': 1}, 'reset must be true or false'),
    ({'zoom': 2, 'zoom_by': 2}, 'zoom or zoom_by'),
    ({'x': 0.5, 'dx': 0.1}, 'x or dx'),
    ({'region': [0, 0, 0.5, 0.5], 'zoom': 2}, 'leave out zoom'),
    ({'region': [0, 0, 0.5]}, 'region must be four numbers'),
    ('zoom=2', 'JSON object'),
])
def test_a_view_request_that_cannot_be_applied_says_why(ctl, update, says):
    with pytest.raises(ValueError, match=says):
        ctl.plan_view(1.0, dict(ctl.VIEW_DEFAULTS), update)


def test_numpy_numbers_are_numbers(ctl):
    zoom, view, clamped = _plan(ctl, {'zoom': np.int64(2), 'x': np.float32(0.25)})
    assert (zoom, view['pan_x'], clamped) == (2.0, 0.25, [])
    with pytest.raises(ValueError, match='zoom must be a number'):
        _plan(ctl, {'zoom': np.bool_(True)})


def test_merge_view_does_not_take_nan_for_a_pan(ctl):
    view = ctl.merge_view({'pan_x': 0.3, 'pan_y': 0.7}, {'pan_x': float('nan'), 'pan_y': 'nan'})
    assert (view['pan_x'], view['pan_y']) == (0.3, 0.7)


@pytest.mark.parametrize('zoom', [1.0, 1.5, 2.2, 3.0, 3.75, 4.0])
@pytest.mark.parametrize('corner', [(0, 0), (1, 0), (0.3, 1), (1, 1)])
def test_a_described_view_sent_back_is_the_same_view_unclamped(ctl, zoom, corner):
    # Pushed into a corner, where the pan sits on a limit that seldom has
    # four decimals.
    _zoom, view, _clamped = _plan(ctl, {'zoom': zoom, 'x': corner[0], 'y': corner[1]})
    described = ctl.describe_view(zoom, view)
    fields = {k: described[k] for k in ('zoom', 'x', 'y', 'rotate', 'flip_h', 'flip_v')}
    again_zoom, again, clamped = ctl.plan_view(zoom, view, fields)
    assert clamped == []
    back = ctl.describe_view(again_zoom, again)
    assert [back[k] for k in fields] == [described[k] for k in fields]
    # The region is worked out from the rounded center, one step of the
    # rounding away at most.
    assert list(back['region'].values()) == pytest.approx(
        list(described['region'].values()), abs=1.5e-4)


def test_a_view_is_described_under_the_names_a_request_takes(ctl):
    view = dict(ctl.VIEW_DEFAULTS, pan_x=0.99, pan_y=0.41, rotate=90)
    described = ctl.describe_view(4.0, view)
    assert described == {
        'zoom': 4.0, 'x': 0.875, 'y': 0.41, 'rotate': 90, 'flip_h': False, 'flip_v': False,
        'region': {'x1': 0.75, 'y1': 0.285, 'x2': 1.0, 'y2': 0.535}}
    # What it reports can be sent back.
    fields = {k: described[k] for k in ('zoom', 'x', 'y', 'rotate', 'flip_h', 'flip_v')}
    zoom, again, clamped = ctl.plan_view(1.0, dict(ctl.VIEW_DEFAULTS, rotate=90), fields)
    assert ctl.describe_view(zoom, again) == described and clamped == []


# ---------- stills ----------

def test_a_centered_region_is_the_streams_own_box_at_that_zoom(ctl):
    assert ctl.centered_region(0.59, 0.41, 4) == pytest.approx(ctl.view_region(4.0, 0.59, 0.41))
    # Closer than the stream goes, and still inside the picture at a corner.
    assert ctl.centered_region(1.0, 1.0, 20) == pytest.approx((0.95, 0.95, 1.0, 1.0))
    for bad in ((0.5, 0.5, 0.5), (0.5, 0.5, 64), ('x', 0.5, 2), (0.5, 0.5, float('nan'))):
        with pytest.raises(ValueError):
            ctl.centered_region(*bad)


def test_grid_lines_sit_at_round_fractions_of_the_whole_picture(ctl):
    lines = ctl.grid_lines((0.0, 0.0, 1.0, 1.0), 640, 480)
    across = [line for line in lines if line['axis'] == 'x']
    assert [line['label'] for line in across] == ['0.1', '0.2', '0.3', '0.4', '0.5', '0.6',
                                                  '0.7', '0.8', '0.9']
    assert [line['pos'] for line in across][:3] == [64, 128, 192]
    down = [line for line in lines if line['axis'] == 'y']
    assert (down[4]['label'], down[4]['pos']) == ('0.5', 240)


def test_a_zoomed_stills_grid_is_finer_and_keeps_whole_picture_labels(ctl):
    # The 4x view about (0.59, 0.41): a quarter of the picture each way.
    lines = ctl.grid_lines((0.465, 0.285, 0.715, 0.535), 800, 600)
    across = [line for line in lines if line['axis'] == 'x']
    assert [line['label'] for line in across] == ['0.475', '0.5', '0.525', '0.55', '0.575',
                                                  '0.6', '0.625', '0.65', '0.675', '0.7']
    # 0.5 is 0.035 into a region 0.25 wide, drawn 800 pixels wide.
    assert across[1]['pos'] == 112
    assert all(0 < line['pos'] < 800 for line in across)


@pytest.mark.parametrize('region,size,labels', [
    # The same quarter of the picture at a 640x480 stream's own pixels: a
    # fine grid would be all lines, so it is as coarse as the whole picture's.
    ((0.465, 0.285, 0.715, 0.535), (160, 120), ['0.5', '0.6', '0.7']),
    # A small part cut from a large frame.
    ((0.62, 0.70, 0.74, 0.80), (391, 244), ['0.625', '0.65', '0.675', '0.7', '0.725']),
    # The whole picture never gets more than nine lines, however large.
    ((0.0, 0.0, 1.0, 1.0), (3264, 2448), ['0.1', '0.2', '0.3', '0.4', '0.5', '0.6', '0.7',
                                          '0.8', '0.9']),
])
def test_a_grid_is_no_denser_than_a_still_can_carry(ctl, region, size, labels):
    lines = ctl.grid_lines(region, *size)
    assert [line['label'] for line in lines if line['axis'] == 'x'] == labels
    for axis in 'xy':
        at = [line['pos'] for line in lines if line['axis'] == axis]
        assert all(b - a >= 40 for a, b in zip(at, at[1:]))


def test_fit_size_only_scales_down(ctl):
    assert ctl.fit_size(3264, 2448, 1600) == (1600, 1200)
    assert ctl.fit_size(480, 640, 320) == (240, 320)
    assert ctl.fit_size(640, 480, 1600) == (640, 480)
    assert ctl.fit_size(640, 480, None) == (640, 480)


def test_a_still_about_a_point_is_a_region(ctl):
    assert ctl.still_region() is None
    assert ctl.still_region(region=[0, 0, 0.5, 0.5]) == [0, 0, 0.5, 0.5]
    assert ctl.still_region(center=(0.75, 0.75), zoom=2) == (0.5, 0.5, 1.0, 1.0)
    for half in (dict(center=(0.5, 0.5)), dict(zoom=2), dict(center=0.5, zoom=2)):
        with pytest.raises(ValueError, match='a center .x, y. and a zoom'):
            ctl.still_region(**half)
    with pytest.raises(ValueError, match='not both'):
        ctl.still_region(region=[0, 0, 1, 1], center=(0.5, 0.5), zoom=2)


def test_a_region_checked_once_is_the_region_the_streamer_checks(ctl):
    from urllib.parse import parse_qs, urlencode

    # Too narrow to survive being written with a few digits.
    narrow = (0.4999996, 0.1, 0.5000004, 0.9)
    query = ctl.still_query(region=narrow)
    assert ctl.parse_still_query(parse_qs(urlencode(query)))['region'] == narrow
    assert ctl.needs_still_support(query)
    assert not ctl.needs_still_support(ctl.still_query(raw=True))
    assert not ctl.needs_still_support(ctl.still_query())


def test_still_options_become_the_streamers_query_and_come_back(ctl):
    from urllib.parse import parse_qs, urlencode

    assert ctl.still_query() == {}
    assert ctl.still_query(raw=True) == {'raw': '1'}
    query = ctl.still_query(region=[0.5, 0.3, 0.7, 0.5], max_size=1600, grid=True,
                            fresh=True, full_res=True)
    assert query == {'region': '0.5,0.3,0.7,0.5', 'max_size': '1600', 'grid': '1',
                     'fresh': '1', 'full_res': '1'}
    # What the streamer reads out of the URL is what was put in.
    assert ctl.parse_still_query(parse_qs(urlencode(query))) == {
        'region': (0.5, 0.3, 0.7, 0.5), 'max_size': 1600, 'grid': True, 'fresh': True,
        'full_res': True, 'raw': False}
    assert ctl.parse_still_query({}) == {
        'region': None, 'max_size': None, 'grid': False, 'fresh': False,
        'full_res': False, 'raw': False}


@pytest.mark.parametrize('options,says', [
    ({'region': [0.5, 0.3, 0.5, 0.5]}, 'region is empty'),
    ({'max_size': 8}, 'max_size'),
    ({'max_size': 800.5}, 'max_size'),
    ({'max_size': True}, 'max_size'),
    ({'raw': True, 'grid': True}, 'raw'),
    ({'raw': True, 'region': [0, 0, 0.5, 0.5]}, 'raw'),
])
def test_still_options_that_cannot_be_used_are_refused(ctl, options, says):
    with pytest.raises(ValueError, match=says):
        ctl.still_query(**options)


@pytest.mark.parametrize('query,says', [
    ({'region': ['0.5,0.5,0.5,0.9']}, 'region is empty'),
    ({'region': ['1,2']}, 'four numbers'),
    ({'max_size': ['4']}, 'max_size must be'),
    ({'max_size': ['big']}, 'max_size must be'),
    ({'raw': ['1'], 'grid': ['1']}, 'raw'),
])
def test_a_snapshot_query_that_cannot_be_used_is_refused(ctl, query, says):
    with pytest.raises(ValueError, match=says):
        ctl.parse_still_query(query)


class FakeCv2:
    """The OpenCV calls a still makes, with numpy doing the work.

    A "JPEG" is the still itself, so a test can see which pixels went in.
    """

    IMWRITE_JPEG_QUALITY, INTER_AREA = 1, 3
    FONT_HERSHEY_SIMPLEX, LINE_AA = 0, 16
    ROTATE_90_CLOCKWISE, ROTATE_180, ROTATE_90_COUNTERCLOCKWISE = 1, 2, 3

    def __init__(self):
        self.resized, self.lines, self.labels, self.quality = [], [], [], None

    def imencode(self, _ext, frame, params):
        self.quality = params
        return True, frame

    def rotate(self, img, code):
        return np.ascontiguousarray(np.rot90(img, -code))

    def resize(self, img, size, interpolation=None):
        self.resized.append((img.shape[:2], size, interpolation))
        return np.full((size[1], size[0], 3), 255, dtype=np.uint8)

    def line(self, img, start, end, _color, _thick):
        self.lines.append((start, end))
        img[:] = 9          # a drawing changes the pixels it is given

    def putText(self, _img, text, *_rest):
        self.labels.append(text)


def _quadrants():
    """A 480x640 frame whose four quarters are 10, 20 / 30, 40."""
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    frame[:240, :320], frame[:240, 320:] = 10, 20
    frame[240:, :320], frame[240:, 320:] = 30, 40
    return frame


def _render(ctl, cv2, frame, **options):
    encoded = {}
    real = cv2.imencode

    def imencode(ext, still, params):
        encoded['still'] = still
        ok, _data = real(ext, still, params)
        return ok, np.frombuffer(b'JPEG', dtype=np.uint8)
    cv2.imencode = imencode
    jpeg, described = ctl.render_still(frame, cv2, **options)
    assert jpeg == b'JPEG'
    return encoded['still'], described


def test_a_still_with_no_options_is_the_frame_itself(ctl):
    cv2, frame = FakeCv2(), _quadrants()
    still, described = _render(ctl, cv2, frame)
    assert still is frame and cv2.resized == []
    assert cv2.quality == [FakeCv2.IMWRITE_JPEG_QUALITY, ctl.STILL_QUALITY]
    assert described == {'width': 640, 'height': 480, 'scale': 1.0, 'grid': False, 'raw': True,
                         'region': {'x1': 0.0, 'y1': 0.0, 'x2': 1.0, 'y2': 1.0},
                         'source': {'width': 640, 'height': 480}}


def test_a_region_is_cut_at_the_cameras_own_pixels(ctl):
    cv2 = FakeCv2()
    still, described = _render(ctl, cv2, _quadrants(), view=dict(ctl.VIEW_DEFAULTS),
                               region=(0.5, 0.5, 1.0, 1.0))
    assert still.shape[:2] == (240, 320) and (still == 40).all()
    assert cv2.resized == []                       # never scaled back up
    assert (described['width'], described['height'], described['scale']) == (320, 240, 1.0)
    assert described['raw'] is False


def test_a_region_is_of_the_picture_as_the_view_turns_it(ctl):
    view = dict(ctl.VIEW_DEFAULTS, rotate=90)
    still, described = _render(ctl, FakeCv2(), _quadrants(), view=view,
                               region=(0.0, 0.0, 0.5, 0.5))
    # Turned a quarter clockwise, the top left holds the frame's bottom left.
    assert still.shape[:2] == (320, 240) and (still == 30).all()
    assert described['source'] == {'width': 480, 'height': 640}


def test_max_size_scales_a_still_down_and_never_up(ctl):
    cv2 = FakeCv2()
    still, described = _render(ctl, cv2, _quadrants(), max_size=320)
    assert still.shape[:2] == (240, 320)
    assert cv2.resized == [((480, 640), (320, 240), FakeCv2.INTER_AREA)]
    assert described['scale'] == 0.5
    cv2.resized.clear()
    _render(ctl, cv2, _quadrants(), max_size=4000)
    assert cv2.resized == []


def test_a_grid_is_drawn_on_a_copy_and_labeled_in_picture_fractions(ctl):
    cv2, frame = FakeCv2(), _quadrants()
    still, described = _render(ctl, cv2, frame, view=dict(ctl.VIEW_DEFAULTS), grid=True)
    assert described['grid'] is True
    assert cv2.labels[:2] == ['0.1', '0.1']        # outline, then the label itself
    assert len(cv2.lines) == 18
    assert (still == 9).all()                      # the drawing is in the still
    assert np.array_equal(frame, _quadrants())     # and not in the frame it came from


def test_a_still_that_does_not_encode_is_none(ctl):
    cv2 = FakeCv2()
    cv2.imencode = lambda *_a: (False, None)
    assert ctl.render_still(_quadrants(), cv2) == (None, None)


# ---------- recordings ----------

def test_recording_options_become_the_streamers_query_and_come_back(ctl):
    from urllib.parse import parse_qs, urlencode
    query = ctl.record_query(2.5, fps=12.5, max_size=640)
    assert ctl.parse_record_query(parse_qs(urlencode(query))) == {
        'duration': 2.5, 'fps': 12.5, 'max_size': 640}
    # What is not asked for is left to the streamer.
    assert ctl.parse_record_query(parse_qs(urlencode(ctl.record_query(5)))) == {
        'duration': 5.0, 'fps': None, 'max_size': None}


@pytest.mark.parametrize('options,says', [
    (dict(duration=0.4), 'duration must be from 0.5 to 60 seconds'),
    (dict(duration=60.5), 'duration must be from 0.5 to 60 seconds'),
    (dict(duration='5'), 'duration must be a number'),
    (dict(duration=True), 'duration must be a number'),
    (dict(duration=float('nan')), 'duration must be a finite number'),
    (dict(duration=5, fps=0.5), 'fps must be from 1 to 60'),
    (dict(duration=5, fps=61), 'fps must be from 1 to 60'),
    (dict(duration=5, max_size=15), 'max_size must be a whole number of pixels'),
    (dict(duration=5, max_size=640.0), 'max_size must be a whole number of pixels'),
])
def test_recording_options_that_cannot_be_used_are_refused(ctl, options, says):
    with pytest.raises(ValueError, match=says):
        ctl.check_recording(**options)


@pytest.mark.parametrize('query,says', [
    ({}, 'duration is required'),
    ({'duration': ['long']}, 'duration must be a number'),
    ({'duration': ['5'], 'fps': ['fast']}, 'fps must be a number'),
    ({'duration': ['5'], 'max_size': ['640.5']}, 'max_size must be a whole number'),
    ({'duration': ['90']}, 'duration must be from'),
])
def test_a_record_query_that_cannot_be_used_is_refused(ctl, query, says):
    with pytest.raises(ValueError, match=says):
        ctl.parse_record_query(query)


def test_numpy_numbers_are_recording_options(ctl):
    checked = ctl.check_recording(np.float64(2), fps=np.int64(10), max_size=np.int64(640))
    assert checked == (2.0, 10.0, 640) and type(checked[2]) is int
    assert ctl.check_still(max_size=np.int32(320)) == (None, 320)


def test_a_recording_that_asks_for_no_rate_gets_the_stream_modes(ctl):
    assert ctl.default_record_fps(15) == 15
    assert ctl.default_record_fps(60) == 30       # no faster than the default limit
    assert ctl.default_record_fps(0.2) == 1
    assert ctl.default_record_fps(None) == 30     # a mode that names no rate


def test_a_videos_frame_is_scaled_down_to_max_size_and_even(ctl):
    assert ctl.video_size(3264, 2448, 1280) == (1280, 960)
    assert ctl.video_size(640, 480, 1280) == (640, 480)       # never scaled up
    assert ctl.video_size(641, 479, 1280) == (640, 478)
    assert ctl.video_size(480, 640, 320) == (240, 320)


def test_a_frame_of_the_videos_size_goes_in_as_it_is(ctl):
    cv2, frame = FakeCv2(), _quadrants()
    assert ctl.fit_frame(frame, (640, 480), cv2) is frame
    assert cv2.resized == []


def test_a_frame_of_the_videos_shape_is_scaled_to_fill_it(ctl):
    cv2 = FakeCv2()
    large = np.zeros((960, 1280, 3), dtype=np.uint8)
    fitted = ctl.fit_frame(large, (640, 480), cv2)
    assert cv2.resized == [((960, 1280), (640, 480), FakeCv2.INTER_AREA)]
    assert fitted.shape == (480, 640, 3) and (fitted == 255).all()


def test_a_frame_of_another_shape_is_scaled_to_fit_between_black_bars(ctl):
    cv2 = FakeCv2()
    turned = np.full((640, 480, 3), 70, dtype=np.uint8)       # the picture after a quarter turn
    fitted = ctl.fit_frame(turned, (640, 480), cv2)
    assert cv2.resized == [((640, 480), (360, 480), FakeCv2.INTER_AREA)]
    assert fitted.shape == (480, 640, 3)
    assert (fitted[:, 140:500] == 255).all()                  # the scaled picture, centered
    assert (fitted[:, :140] == 0).all() and (fitted[:, 500:] == 0).all()


class FakeWriter:
    """An OpenCV video writer that keeps the frames it is given."""

    def __init__(self, opened=True):
        self.opened, self.frames, self.released = opened, [], False

    def isOpened(self):
        return self.opened

    def write(self, frame):
        self.frames.append(frame)

    def release(self):
        self.released = True


class RecordingCv2(FakeCv2):
    """FakeCv2 whose VideoWriter is one FakeWriter, opened with ``opened_with``."""

    def __init__(self, opened=True):
        super().__init__()
        self.writer, self.opened_with = FakeWriter(opened), None

    def VideoWriter_fourcc(self, *chars):
        return ''.join(chars)

    def VideoWriter(self, path, fourcc, fps, size):
        self.opened_with = (path, fourcc, fps, size)
        return self.writer


class FakeClock:
    """A clock that moves only when something sleeps on it."""

    def __init__(self):
        self.at, self.slept = 100.0, []

    def now(self):
        return self.at

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.at += seconds


def _record(ctl, cv2, clock, newest_frame, duration=2, fps=4, **options):
    return ctl.record_video('clip.mp4', newest_frame, cv2, duration, fps, (640, 480),
                            now=clock.now, sleep=clock.sleep, **options)


def _camera_at(clock, fps):
    """A camera that has made frame n, filled with n, after n/fps seconds."""
    made = {}

    def newest_frame():
        number = int((clock.at - 100.0) * fps)
        return made.setdefault(number, np.full((480, 640, 3), number, dtype=np.uint8))
    return newest_frame


def test_a_recording_takes_the_newest_frame_once_every_frame_time(ctl):
    cv2, clock = RecordingCv2(), FakeClock()
    described = _record(ctl, cv2, clock, _camera_at(clock, 2), file_size=lambda path: 0)
    assert cv2.opened_with == ('clip.mp4', 'mp4v', 4, (640, 480))
    # The camera makes two frames a second and the video holds four: each
    # frame goes in twice, and the video lasts as long as the scene did.
    assert [int(frame[0, 0, 0]) for frame in cv2.writer.frames] == [0, 0, 1, 1, 2, 2, 3, 3]
    # The last frame has its frame time too: the recording takes two seconds.
    assert clock.slept == [0.25] * 8
    assert described == {'width': 640, 'height': 480, 'fps': 4, 'frames': 8, 'camera_frames': 4,
                         'stalled_s': 0.25, 'duration_s': 2.0, 'truncated': None,
                         'codec': 'mp4v'}
    assert cv2.writer.released


@pytest.mark.parametrize('duration,fps,frames', [
    (0.5, 5, 3),        # 2.5 frames: never shorter than was asked for
    (2.5, 1, 3),
    (0.5, 1, 1),
    (0.7, 10, 7),       # 0.7 * 10 is a little over 7 in floating point
    (2, 12.5, 25),
])
def test_a_video_holds_the_whole_frames_that_cover_its_duration(ctl, duration, fps, frames):
    cv2, clock = RecordingCv2(), FakeClock()
    described = _record(ctl, cv2, clock, _camera_at(clock, fps), duration=duration, fps=fps,
                        file_size=lambda path: 0)
    assert (described['frames'], described['truncated']) == (frames, None)
    assert clock.at - 100.0 == pytest.approx(frames / fps)     # as long as the video plays


def test_a_camera_that_stops_shows_in_the_camera_frames_and_the_time_stalled(ctl):
    cv2, clock = RecordingCv2(), FakeClock()
    last = np.zeros((480, 640, 3), dtype=np.uint8)
    described = _record(ctl, cv2, clock, lambda: last, file_size=lambda path: 0)
    assert (described['frames'], described['camera_frames']) == (8, 1)
    assert described['stalled_s'] == 1.75       # from the first frame to the last


def test_a_frame_is_fit_once_however_often_it_goes_in(ctl):
    cv2, clock = RecordingCv2(), FakeClock()
    made = {}

    def large_frame():
        number = int((clock.at - 100.0) * 2)
        return made.setdefault(number, np.zeros((960, 1280, 3), dtype=np.uint8))
    _record(ctl, cv2, clock, large_frame, file_size=lambda path: 0)
    assert len(cv2.writer.frames) == 8 and len(cv2.resized) == 4


def test_a_recording_stops_when_its_file_reaches_the_size_limit(ctl):
    cv2, clock = RecordingCv2(), FakeClock()
    described = _record(ctl, cv2, clock, _camera_at(clock, 4), max_bytes=3000,
                        file_size=lambda path: 1000 * len(cv2.writer.frames))
    assert len(cv2.writer.frames) == 3
    assert (described['frames'], described['duration_s'], described['truncated']) == (
        3, 0.75, 'size')
    assert cv2.writer.released


def test_an_encoder_slower_than_the_frame_rate_stops_when_the_time_is_up(ctl):
    cv2, clock = RecordingCv2(), FakeClock()

    def slow_write(frame):
        clock.at += 0.5                 # two frame times for each frame
        cv2.writer.frames.append(frame)
    cv2.writer.write = slow_write
    described = _record(ctl, cv2, clock, _camera_at(clock, 4), file_size=lambda path: 0)
    assert clock.slept == []            # behind from the first frame on
    # Half the frames in the two seconds that were asked for, and no longer.
    assert clock.at - 100.0 == 2.0
    assert (described['frames'], described['duration_s'], described['truncated']) == (
        4, 1.0, 'slow')


def test_frames_of_another_size_are_fit_to_the_videos(ctl):
    cv2, clock = RecordingCv2(), FakeClock()
    shapes = iter([(480, 640), (640, 480), (960, 1280), (480, 640)])
    _record(ctl, cv2, clock, lambda: np.zeros((*next(shapes), 3), dtype=np.uint8),
            duration=1, file_size=lambda path: 0)
    assert [frame.shape for frame in cv2.writer.frames] == [(480, 640, 3)] * 4


def test_a_video_this_opencv_cannot_write_is_an_error(ctl):
    cv2, clock = RecordingCv2(opened=False), FakeClock()
    with pytest.raises(RuntimeError, match='could not open an MPEG-4 video file'):
        _record(ctl, cv2, clock, _camera_at(clock, 4))
    assert cv2.writer.frames == [] and cv2.writer.released
