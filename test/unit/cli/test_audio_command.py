# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for ``cli/commands/measurement/audio.py`` -- the `lager audio`
command layer.

``post_net_command`` and the box resolver are patched on the module, so nothing
resolves a real box, takes a lock, or opens a socket. What lives here:

  * what each subcommand sends to the box (action, band, threshold, timeout);
  * the exit code: `detect` and the `wait-*` commands exit 1 when the answer
    is "no", which is how a shell script branches on them;
  * `record` writing the decoded WAV to disk.
"""

import base64
import json
from importlib import import_module
from types import SimpleNamespace
from unittest import mock

import pytest
from click.testing import CliRunner

audio_mod = import_module('cli.commands.measurement.audio')


@pytest.fixture
def box(monkeypatch):
    """Patch the box away; returns the list of (action, params) sent."""
    class Sent(list):
        reply = None

    sent = Sent()
    reply = {'value': {}, 'message': 'ok'}

    def post(ctx, box_addr, netname, action, role=None, quiet=False,
             http_timeout=None, unknown_means_old_box=False, **params):
        sent.append({'netname': netname, 'action': action, 'role': role,
                     'http_timeout': http_timeout, 'params': params,
                     'unknown_means_old_box': unknown_means_old_box})
        return dict(reply)

    monkeypatch.setattr(audio_mod, 'post_net_command', post)
    monkeypatch.setattr(audio_mod, 'resolve_box_locked', lambda ctx, box, what: '10.0.0.5')
    monkeypatch.setattr(audio_mod, 'resolve_box', lambda ctx, box, read_only=False: '10.0.0.5')
    monkeypatch.setattr(audio_mod, 'get_default_net', lambda ctx, kind: None)
    sent.reply = reply
    return sent


def invoke(args):
    return CliRunner().invoke(audio_mod.audio, args, obj=SimpleNamespace(),
                              catch_exceptions=False)


class TestBandOption:
    @pytest.mark.parametrize('text, band', [
        ('150-300', [150.0, 300.0]),
        ('150,300', [150.0, 300.0]),
        ('80.5-120hz', [80.5, 120.0]),
    ])
    def test_forms_that_parse(self, text, band):
        assert audio_mod._band_callback(None, None, text) == band

    @pytest.mark.parametrize('text', ['300-150', '150', 'abc', '100-100', '-5-10'])
    def test_forms_that_do_not(self, text):
        import click
        with pytest.raises(click.BadParameter):
            audio_mod._band_callback(None, None, text)


class TestSubcommands:
    def test_level_sends_the_band_and_widens_the_http_timeout(self, box):
        box.reply['value'] = {'rms_dbfs': -40.0}
        result = invoke(['mic1', 'level', '--duration', '2', '--band', '150-300'])
        assert result.exit_code == 0
        (call,) = box
        assert call['netname'] == 'mic1' and call['action'] == 'level'
        assert call['role'] == 'audio'
        assert call['params'] == {'duration': 2.0, 'band': [150.0, 300.0]}
        assert call['http_timeout'] == 2.0 + audio_mod.HTTP_MARGIN_S

    def test_noise_floor(self, box):
        invoke(['mic1', 'noise-floor'])
        assert box[0]['action'] == 'noise-floor'
        assert box[0]['params'] == {'duration': 1.0}

    def test_unset_options_are_not_sent(self, box):
        invoke(['mic1', 'detect', '--baseline-dbfs', '-70'])
        assert box[0]['params'] == {'duration': 1.0, 'baseline_dbfs': -70.0}

    def test_detect_exits_0_when_sound_is_present(self, box):
        box.reply['value'] = {'present': True}
        assert invoke(['mic1', 'detect', '--threshold-dbfs', '-50']).exit_code == 0

    def test_detect_exits_1_when_it_is_not(self, box):
        box.reply['value'] = {'present': False}
        assert invoke(['mic1', 'detect', '--threshold-dbfs', '-50']).exit_code == 1

    @pytest.mark.parametrize('command', ['wait-for-sound', 'wait-for-silence'])
    def test_wait_commands_use_the_timeout_and_exit_by_the_answer(self, box, command):
        box.reply['value'] = {'met': True}
        ok = invoke(['mic1', command, '--timeout', '3', '--threshold-dbfs', '-50'])
        assert ok.exit_code == 0
        assert box[0]['action'] == command
        assert box[0]['params']['timeout'] == 3.0
        assert box[0]['http_timeout'] == 3.0 + audio_mod.HTTP_MARGIN_S
        box.reply['value'] = {'met': False}
        assert invoke(['mic1', command, '--threshold-dbfs', '-50']).exit_code == 1

    def test_json_output_carries_the_net_and_action(self, box):
        box.reply['value'] = {'present': True, 'level_dbfs': -30.0}
        result = invoke(['mic1', 'detect', '--threshold-dbfs', '-50', '--json'])
        out = json.loads(result.output)
        assert out['netname'] == 'mic1' and out['action'] == 'detect'
        assert out['value']['present'] is True

    def test_no_net_lists_the_audio_nets(self, box):
        with mock.patch.object(audio_mod, 'display_nets') as display:
            result = invoke([])
        assert result.exit_code == 0
        assert display.call_args[0][3] == 'audio'
        assert not box


class TestRecord:
    def test_record_writes_the_decoded_wav(self, box, tmp_path):
        wav = b'RIFF....WAVEfmt '
        box.reply['value'] = {'wav_base64': base64.b64encode(wav).decode(),
                              'duration_s': 2.0, 'sample_rate': 48000}
        out = tmp_path / 'clip.wav'
        result = invoke(['mic1', 'record', '--duration', '2', '--out', str(out)])
        assert result.exit_code == 0
        assert out.read_bytes() == wav
        assert box[0]['params'] == {'duration': 2.0}

    def test_record_defaults_the_file_name_to_the_net(self, box):
        box.reply['value'] = {'wav_base64': base64.b64encode(b'x').decode()}
        with CliRunner().isolated_filesystem():
            result = invoke(['mic1', 'record'])
            assert result.exit_code == 0
            import os
            assert os.path.exists('mic1.wav')

    def test_record_with_no_audio_in_the_reply_fails(self, box):
        box.reply['value'] = {}
        result = CliRunner().invoke(audio_mod.audio, ['mic1', 'record'],
                                    obj=SimpleNamespace())
        assert result.exit_code != 0
        assert 'no audio' in result.output.lower()


class TestSpectrum:
    def test_sends_the_options_and_prints_the_tones(self, box):
        box.reply['message'] = '120.0 Hz'
        result = invoke(['mic1', 'spectrum', '--peaks', '3', '--band', '50-500'])
        assert result.exit_code == 0 and '120.0 Hz' in result.output
        assert box[0]['action'] == 'spectrum'
        assert box[0]['params'] == {'duration': 3.0, 'peaks': 3, 'band': [50.0, 500.0]}
        assert box[0]['http_timeout'] == 3.0 + audio_mod.HTTP_MARGIN_S

    @pytest.mark.parametrize('action', ['spectrum', 'spectrogram'])
    def test_a_box_without_the_action_is_reported_as_old(self, box, action):
        box.reply['value'] = {'png_base64': 'iVBORw=='}
        with CliRunner().isolated_filesystem():
            invoke(['mic1', action])
        assert box[0]['unknown_means_old_box'] is True

    @pytest.mark.parametrize('peaks', ['0', '101'])
    def test_a_bad_peak_count_is_a_usage_error(self, box, peaks):
        assert invoke(['mic1', 'spectrum', '--peaks', peaks]).exit_code == 2
        assert not box


class TestSpectrogram:
    def test_writes_the_decoded_png(self, box, tmp_path):
        box.reply['value'] = {'png_base64': base64.b64encode(b'PNG').decode(),
                              'duration_s': 2.0, 'band_hz': [50, 500],
                              'scale_dbfs': [-100, -20]}
        out = tmp_path / 'fan.png'
        result = invoke(['mic1', 'spectrogram', '--duration', '2', '--band', '50-500',
                         '--out', str(out), '--json'])
        assert result.exit_code == 0 and out.read_bytes() == b'PNG'
        assert box[0]['params'] == {'duration': 2.0, 'band': [50.0, 500.0]}
        assert json.loads(result.output) == {
            'netname': 'mic1', 'action': 'spectrogram', 'path': str(out), 'bytes': 3,
            'duration_s': 2.0, 'band_hz': [50, 500], 'scale_dbfs': [-100, -20]}

    def test_defaults_the_file_name_to_the_net(self, box):
        box.reply['value'] = {'png_base64': base64.b64encode(b'PNG').decode()}
        with CliRunner().isolated_filesystem():
            assert invoke(['mic1', 'spectrogram']).exit_code == 0
            with open('mic1.png', 'rb') as f:
                assert f.read() == b'PNG'

    def test_no_image_in_the_reply_fails(self, box):
        assert invoke(['mic1', 'spectrogram']).exit_code == 1


class TestNonObjectValue:
    """A reply whose value is a number, list or string is an error, not a traceback."""

    @pytest.mark.parametrize('args, action', [
        (['mic1', 'detect'], 'detect'),
        (['mic1', 'wait-for-sound'], 'wait-for-sound'),
        (['mic1', 'wait-for-silence'], 'wait-for-silence'),
        (['mic1', 'record'], 'record'),
    ])
    @pytest.mark.parametrize('value', [5, [1, 2], 'x'])
    def test_exits_1_naming_the_reply(self, box, args, action, value):
        box.reply['value'] = value
        result = invoke(args)
        assert result.exit_code == 1, result.output
        assert f"unexpected {action} reply for net 'mic1'" in result.output


class TestDurationRange:
    """A capture time the box would refuse is a usage error before any request.

    A duration of -15 or less made the HTTP timeout (duration + margin) zero or
    negative, which requests rejects with a bare ValueError: a traceback.
    """

    @pytest.mark.parametrize('args', [
        ['mic1', 'level', '--duration', '-20'],
        ['mic1', 'noise-floor', '--duration', '0'],
        ['mic1', 'detect', '--duration', 'nan'],
        ['mic1', 'wait-for-sound', '--timeout', '-30'],
        ['mic1', 'wait-for-silence', '--timeout', '61'],
        ['mic1', 'record', '--duration', '31'],
        ['mic1', 'detect', '--threshold-dbfs', 'nan'],
    ])
    def test_out_of_range_is_a_usage_error(self, box, args):
        result = invoke(args)
        assert result.exit_code == 2, result.output
        assert box == []

    def test_bounds_are_accepted(self, box):
        assert invoke(['mic1', 'level', '--duration', '0.1']).exit_code == 0
        assert invoke(['mic1', 'level', '--duration', '60']).exit_code == 0
        assert len(box) == 2
