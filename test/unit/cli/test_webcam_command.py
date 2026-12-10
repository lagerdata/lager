# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for ``cli/commands/utility/webcam.py`` -- the `lager webcam`
command layer.

What lives only here:

  * the viewer link on an access-gated box. A browser cannot attach a
    sign-in token to a plain link, so the CLI has to put it in the query
    string; a regression here silently hands users a link that 401s.
  * the origin fields (``source``/``started_by``) on the start wire, which
    other surfaces sharing the box rely on to label CLI-started streams.
  * ``snapshot`` writing the decoded frame to disk, and ``record`` the
    decoded video.

``post_net_command`` and the box resolver are patched on the webcam module,
so nothing resolves a real box, takes a lock, or opens a socket.
"""

import base64
import json
import time
from importlib import import_module
from types import SimpleNamespace
from unittest import mock

import pytest
from click.testing import CliRunner

from cli import exit_codes

# import_module for the same reason as test_login_commands.py: the package
# __init__ re-exports `webcam` as a click Group, shadowing the module name.
webcam_mod = import_module('cli.commands.utility.webcam')


def _invoke(args):
    result = CliRunner().invoke(webcam_mod.webcam, args, obj=SimpleNamespace(),
                                catch_exceptions=False)
    try:
        stderr = result.stderr
    except ValueError:
        stderr = ''
    output = result.output
    if stderr and stderr not in output:
        output += stderr
    return result, output


def _gate(monkeypatch, auth_url='http://plane.example', token='tok.en', ttl=900,
          terminal=True):
    """Make box 10.0.0.5 look access-gated with (or without) a stored token.

    ``terminal`` makes stdout look like a terminal, the only place a link
    with the token in it is printed. Returns the list of keyword arguments
    each token lookup was made with.
    """
    monkeypatch.setattr('cli.output.stdout_is_tty', lambda: terminal)
    lookups = []

    def access_token_for(url, **kwargs):
        lookups.append(kwargs)
        return token

    monkeypatch.delenv('LAGER_GATEWAY_TOKEN', raising=False)
    monkeypatch.setattr('cli.gateway_auth.auth_server_for_box',
                        lambda ip: auth_url)
    monkeypatch.setattr('cli.gateway_auth.access_token_for', access_token_for)
    monkeypatch.setattr('cli.gateway_auth._token_expires_at',
                        lambda tok: time.time() + ttl)
    return lookups


GATE = ('http://plane.example', 'tok')


class TestGatedToken:
    def test_ungated_box_has_no_token(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        assert webcam_mod._gated_token('10.0.0.5') == (None, None)

    def test_link_token_asks_for_most_of_a_lifetime(self, monkeypatch):
        # A link cannot be refreshed once printed, so the lookup asks for a
        # token with at least half its lifetime left.
        lookups = _gate(monkeypatch, token='tok')
        assert webcam_mod._gated_token('10.0.0.5') == ('http://plane.example', 'tok')
        assert lookups == [{'min_remaining_fraction': 0.5}]


class TestViewerUrl:
    def test_ungated_box_leaves_url_alone(self):
        assert webcam_mod._viewer_url('http://10.0.0.5:8086/', (None, None)) == \
            'http://10.0.0.5:8086/'

    def test_gated_box_appends_token(self):
        assert webcam_mod._viewer_url('http://10.0.0.5:8086/',
                                      ('http://plane.example', 'a b/c')) == \
            'http://10.0.0.5:8086/?token=a%20b%2Fc'

    def test_existing_query_is_extended_not_replaced(self):
        assert webcam_mod._viewer_url('http://10.0.0.5:8086/?x=1',
                                      ('http://plane.example', 't')) == \
            'http://10.0.0.5:8086/?x=1&token=t'

    def test_gated_box_without_login_leaves_url_alone(self):
        assert webcam_mod._viewer_url('http://10.0.0.5:8086/',
                                      ('http://plane.example', None)) == \
            'http://10.0.0.5:8086/'

    def test_none_url_passes_through(self):
        assert webcam_mod._viewer_url(None, GATE) is None


def _note(capsys, gate, **kwargs):
    printed = webcam_mod._gated_link_note(gate, 'bench', **kwargs)
    return printed, capsys.readouterr().out


class TestGatedLinkNote:
    def test_ungated_prints_nothing(self, capsys):
        assert _note(capsys, (None, None)) == (False, '')

    def test_signed_in_note_promises_only_the_open_window(self, capsys, monkeypatch):
        # Opening the link trades the token for a gateway session whose length
        # depends on the gateway, so the note must not promise how long the
        # viewer lasts -- only how long the link can still be opened.
        _gate(monkeypatch, ttl=14 * 60 + 50)
        printed, out = _note(capsys, GATE)
        assert printed
        assert out == (
            'Open this link within 15 minutes; it carries your sign-in.\n'
            'If it has expired, or the viewer later asks for sign-in, run: '
            'lager webcam url --box bench\n')
        assert 'valid for' not in out

    def test_several_links_and_one_minute(self, capsys, monkeypatch):
        _gate(monkeypatch, ttl=20)
        _printed, out = _note(capsys, GATE, links=2, refresh='lager x')
        assert out.startswith(
            'Open these links within 1 minute; they carry your sign-in.\n'
            'If they have expired')
        assert out.rstrip().endswith('run: lager x')

    def test_pinned_token_claims_no_minute_count(self, capsys, monkeypatch):
        # A pinned CI token is opaque, so there is no `exp` to read: the
        # minute count would report a token minted for a week as one minute.
        _gate(monkeypatch)
        monkeypatch.setenv('LAGER_GATEWAY_TOKEN', 'ci-token')
        printed, out = _note(capsys, ('http://plane.example', 'ci-token'))
        assert printed
        assert 'LAGER_GATEWAY_TOKEN' in out
        assert 'minute' not in out
        assert out.rstrip().endswith('lager webcam url --box bench')

    def test_no_stored_login_points_at_login(self, capsys):
        printed, out = _note(capsys, ('http://plane.example', None))
        assert printed
        assert 'lager login http://plane.example' in out
        assert 'Open this link' not in out


def _lines(output):
    return output.splitlines()


class TestStart:
    def setup_method(self):
        self.post = mock.patch.object(
            webcam_mod, 'post_net_command',
            return_value={'message': 'ok',
                          'value': {'url': 'http://10.0.0.5:8086/', 'port': 8086}}).start()
        mock.patch.object(webcam_mod, '_get_box_ip_address',
                          return_value='10.0.0.5').start()
        mock.patch('cli.box_storage.get_lager_user', return_value='alice').start()

    def teardown_method(self):
        mock.patch.stopall()

    def test_start_records_cli_origin_on_the_wire(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output
        kwargs = self.post.call_args.kwargs
        assert kwargs['source'] == 'cli'
        assert kwargs['started_by'] == 'alice'
        assert kwargs['box_ip'] == '10.0.0.5'
        assert self.post.call_args.args[3] == 'start'
        assert 'token' not in output

    def test_ungated_layout(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert _lines(output)[-5:] == [
            'Webcam URL:',
            'http://10.0.0.5:8086/',
            'Open this URL in your browser to view the live feed.',
            '',
            'To stop the stream: lager webcam cam1 stop --box bench',
        ]

    def test_gated_layout(self, monkeypatch):
        # The link alone on its line, the note directly under it, the stop
        # hint last, and no second "open this in your browser" line.
        lookups = _gate(monkeypatch, token='tok', ttl=14 * 60 + 5)
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert _lines(output)[-6:] == [
            'Webcam URL:',
            'http://10.0.0.5:8086/?token=tok',
            'Open this link within 14 minutes; it carries your sign-in.',
            'If it has expired, or the viewer later asks for sign-in, run: '
            'lager webcam url --box bench',
            '',
            'To stop the stream: lager webcam cam1 stop --box bench',
        ]
        assert 'in your browser' not in output
        # One lookup serves the link and the note, so they agree on a token.
        assert lookups == [{'min_remaining_fraction': 0.5}]

    def test_open_opens_the_printed_link(self, monkeypatch):
        _gate(monkeypatch, token='tok', ttl=900)
        opened = []
        monkeypatch.setattr('webbrowser.open', lambda url: opened.append(url) or True)
        result, output = _invoke(['cam1', 'start', '--open', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert opened == ['http://10.0.0.5:8086/?token=tok']
        # The same layout as without --open: link, note, stop hint last.
        assert _lines(output)[-6:-4] == ['Webcam URL:', 'http://10.0.0.5:8086/?token=tok']
        assert _lines(output)[-1] == 'To stop the stream: lager webcam cam1 stop --box bench'

    def test_open_on_an_ungated_box_drops_the_open_it_yourself_line(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        opened = []
        monkeypatch.setattr('webbrowser.open', lambda url: opened.append(url) or True)
        result, output = _invoke(['cam1', 'start', '--open', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert opened == ['http://10.0.0.5:8086/']
        assert 'in your browser' not in output

    def test_open_with_a_browser_that_will_not_open(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)

        def broken(url):
            raise RuntimeError('no display')
        monkeypatch.setattr('webbrowser.open', broken)
        result, output = _invoke(['cam1', 'start', '--open', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert output.count('http://10.0.0.5:8086/') == 1
        assert 'open the link above yourself' in output

    def test_open_with_no_browser_found(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        monkeypatch.setattr('webbrowser.open', lambda url: False)
        result, output = _invoke(['cam1', 'start', '--open', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert output.count('http://10.0.0.5:8086/') == 1
        assert 'no browser was found' in output
        assert 'open the link above yourself' in output

    def test_no_open_never_touches_the_browser(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)

        def forbidden(url):
            raise AssertionError('browser opened without --open')
        monkeypatch.setattr('webbrowser.open', forbidden)
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output

    def test_pinned_token_link(self, monkeypatch):
        _gate(monkeypatch, token='ci-token')
        monkeypatch.setenv('LAGER_GATEWAY_TOKEN', 'ci-token')
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert 'http://10.0.0.5:8086/?token=ci-token' in _lines(output)
        assert 'LAGER_GATEWAY_TOKEN' in output
        assert 'minute' not in output
        assert _lines(output)[-1].startswith('To stop the stream: ')

    def test_gated_box_without_login_points_at_login(self, monkeypatch):
        _gate(monkeypatch, token=None)
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output
        lines = _lines(output)
        link = lines.index('http://10.0.0.5:8086/')
        assert 'lager login http://plane.example' in lines[link + 1]
        assert 'in your browser' not in output

    def test_printed_stop_hint_is_a_command_that_parses(self, monkeypatch):
        # The hint is the line a first-time user copies. It used to print
        # `webcam stop cam1`, which click rejects with "unexpected extra
        # argument" before it reaches the box: NETNAME comes first. Replay
        # the printed line through the group rather than string-matching it,
        # so the two can never drift.
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        result, output = _invoke(['cam1', 'start', '--box', 'bench'])
        assert result.exit_code == 0, output
        hint = next(line for line in output.splitlines()
                    if line.startswith('To stop the stream: '))
        assert hint.endswith('lager webcam cam1 stop --box bench'), hint

        replay, replay_output = _invoke(hint.split('lager webcam ', 1)[1].split())
        assert replay.exit_code == 0, replay_output
        assert self.post.call_args.args[3] == 'stop'

    def test_start_all_stop_hint_replays_too(self, monkeypatch):
        # Same contract for the all-nets pair, which prints its own hint.
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        with mock.patch.object(webcam_mod, '_list_webcam_nets',
                               return_value=[{'name': 'cam1'}]):
            result, output = _invoke(['start-all', '--box', 'bench'])
            assert result.exit_code == 0, output
            hint = next(line for line in output.splitlines()
                        if line.startswith('To stop all streams: '))
            assert hint.endswith('lager webcam stop-all --box bench'), hint

            replay, replay_output = _invoke(hint.split('lager webcam ', 1)[1].split())
        assert replay.exit_code == 0, replay_output
        assert self.post.call_args.args[3] == 'stop'

    def test_start_all_gated_layout(self, monkeypatch):
        _gate(monkeypatch, token='tok', ttl=900)
        with mock.patch.object(webcam_mod, '_list_webcam_nets',
                               return_value=[{'name': 'cam1'}, {'name': 'cam2'}]):
            result, output = _invoke(['start-all', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert _lines(output)[-8:] == [
            '  cam1: started',
            '  http://10.0.0.5:8086/?token=tok',
            '  cam2: started',
            '  http://10.0.0.5:8086/?token=tok',
            'Open these links within 15 minutes; they carry your sign-in.',
            'If they have expired, or the viewer later asks for sign-in, run: '
            'lager webcam url --box bench',
            '',
            'To stop all streams: lager webcam stop-all --box bench',
        ]
        assert 'in your browser' not in output


class TestUrl:
    def _run(self):
        mock.patch.object(webcam_mod, '_get_box_ip_address',
                          return_value='10.0.0.5').start()
        mock.patch.object(webcam_mod, '_list_webcam_nets',
                          return_value=[{'name': 'cam1'}, {'name': 'cam2'}]).start()

        def fake_post(ctx, box_addr, net, action, **kw):
            assert action == 'status'
            if net == 'cam1':
                return {'value': {'running': True, 'url': 'http://10.0.0.5:8086/',
                                  'port': 8086, 'video_device': '/dev/video0',
                                  'source': 'api', 'started_by': 'bob'}}
            return {'value': {'running': False}}

        mock.patch.object(webcam_mod, 'post_net_command', side_effect=fake_post).start()
        try:
            return _invoke(['url', '--box', 'bench'])
        finally:
            mock.patch.stopall()

    def test_lists_origin_and_tokenises(self, monkeypatch):
        _gate(monkeypatch, token='tok', ttl=120)
        result, output = self._run()
        assert result.exit_code == 0, output
        assert 'cam2' not in output
        assert _lines(output) == [
            'Active webcam streams on 10.0.0.5:',
            '',
            'cam1:',
            '  Port: 8086',
            '  Device: /dev/video0',
            '  Origin: started via api by bob',
            '  http://10.0.0.5:8086/?token=tok',
            'Open this link within 2 minutes; it carries your sign-in.',
            'If it has expired, or the viewer later asks for sign-in, run: '
            'lager webcam url --box bench',
        ]

    def test_ungated_ends_with_the_link(self, monkeypatch):
        monkeypatch.setattr('cli.gateway_auth.auth_server_for_box', lambda ip: None)
        result, output = self._run()
        assert result.exit_code == 0, output
        assert _lines(output)[-1] == '  http://10.0.0.5:8086/'


class TestSnapshot:
    def setup_method(self):
        self.frame = b'\xff\xd8not-really-a-jpeg'
        self.post = mock.patch.object(
            webcam_mod, 'post_net_command',
            return_value={'message': 'Snapshot captured',
                          'value': {'jpeg_base64': base64.b64encode(self.frame).decode(),
                                    'bytes': len(self.frame)}}).start()
        mock.patch.object(webcam_mod, '_get_box_ip_address',
                          return_value='10.0.0.5').start()

    def teardown_method(self):
        mock.patch.stopall()

    def test_writes_decoded_frame_to_out(self, tmp_path):
        out = tmp_path / 'frame.jpg'
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench', '--out', str(out)])
        assert result.exit_code == 0, output
        assert out.read_bytes() == self.frame
        assert f'Saved {out} ({len(self.frame)} bytes)' in output
        assert self.post.call_args.args[2:4] == ('cam1', 'snapshot')

    def test_default_filename_is_net_and_timestamp(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench'])
        assert result.exit_code == 0, output
        files = list(tmp_path.glob('cam1-*.jpg'))
        assert len(files) == 1
        assert files[0].read_bytes() == self.frame

    def test_requires_net_name(self):
        mock.patch.object(webcam_mod, 'get_default_net', return_value=None).start()
        result, output = _invoke(['snapshot', '--box', 'bench'])
        assert result.exit_code != 0
        assert 'NET_NAME required' in output

    def test_plain_snapshot_sends_no_options(self, tmp_path):
        _invoke(['cam1', 'snapshot', '--box', 'bench', '--out', str(tmp_path / 'f.jpg')])
        kwargs = self.post.call_args.kwargs
        assert not {'region', 'center', 'zoom', 'max_size', 'grid', 'fresh', 'full_res'} & set(kwargs)
        assert kwargs['http_timeout'] == webcam_mod.WEBCAM_TIMEOUT


FRAME = {'width': 816, 'height': 612, 'scale': 1.0, 'grid': True, 'raw': False, 'seq': None,
         'age': 0.4, 'region': {'x1': 0.465, 'y1': 0.285, 'x2': 0.715, 'y2': 0.535},
         'source': {'width': 3264, 'height': 2448}}


class TestSnapshotOptions:
    """The options that make a still of its own, and what describes it."""

    def setup_method(self):
        self.jpeg = b'\xff\xd8a-still'
        self.value = {'jpeg_base64': base64.b64encode(self.jpeg).decode(),
                      'bytes': len(self.jpeg), 'frame': dict(FRAME)}
        self.post = mock.patch.object(
            webcam_mod, 'post_net_command',
            side_effect=lambda *a, **k: {'message': 'Snapshot captured', 'value': self.value}).start()
        mock.patch.object(webcam_mod, '_get_box_ip_address', return_value='10.0.0.5').start()

    def teardown_method(self):
        mock.patch.stopall()

    def test_options_reach_the_box_and_the_frame_is_described(self, tmp_path, monkeypatch):
        out = tmp_path / 'motor.jpg'
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench', '--out', str(out),
                                  '--center', '0.59,0.41', '--zoom', '4', '--full-res',
                                  '--max-size', '1600', '--grid', '--fresh'])
        assert result.exit_code == 0, output
        kwargs = self.post.call_args.kwargs
        assert kwargs['center'] == [0.59, 0.41] and kwargs['zoom'] == 4.0
        assert (kwargs['full_res'], kwargs['grid'], kwargs['fresh'], kwargs['max_size']) == (
            True, True, True, 1600)
        # Reopening the camera for the still outlasts the usual timeout.
        assert kwargs['http_timeout'] == webcam_mod.WEBCAM_STILL_TIMEOUT
        assert out.read_bytes() == self.jpeg
        assert (f'Saved {out} ({len(self.jpeg)} bytes, 816x612, '
                'x 0.465 to 0.715, y 0.285 to 0.535)') in output

    def test_region_is_sent_as_four_numbers(self, tmp_path):
        _invoke(['cam1', 'snapshot', '--box', 'bench', '--out', str(tmp_path / 'f.jpg'),
                 '--region', '0.5,0.3,0.7,0.5'])
        assert self.post.call_args.kwargs['region'] == [0.5, 0.3, 0.7, 0.5]

    def test_json_output_carries_the_frame(self, tmp_path, monkeypatch):
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        out = tmp_path / 'f.jpg'
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench', '--out', str(out), '--grid'])
        assert result.exit_code == 0, output
        assert json.loads(output) == {'netname': 'cam1', 'path': str(out),
                                      'bytes': len(self.jpeg), 'frame': FRAME}

    def test_a_box_without_the_options_is_an_error_and_saves_nothing(self, tmp_path):
        # An older box ignores the options and answers with the stream's
        # picture, which is not the one asked for.
        del self.value['frame']
        out = tmp_path / 'f.jpg'
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench', '--out', str(out),
                                  '--region', '0.5,0.3,0.7,0.5'])
        assert result.exit_code == exit_codes.NOT_SUPPORTED
        assert 'does not support the snapshot options' in output
        assert 'lager update --box bench' in output
        assert not out.exists()

    def test_a_folder_that_does_not_exist_is_found_before_the_box_is_asked(self, tmp_path):
        out = tmp_path / 'missing' / 'f.jpg'
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench', '--full-res',
                                  '--out', str(out)])
        assert result.exit_code == 2
        assert f'The folder for --out does not exist: {tmp_path / "missing"}' in output
        self.post.assert_not_called()

    @pytest.mark.parametrize('args,says', [
        (['--center', '0.5,0.5'], '--center and --zoom go together'),
        (['--zoom', '2'], '--center and --zoom go together'),
        (['--center', '0.5,0.5', '--zoom', '2', '--region', '0,0,1,1'], 'not both'),
        (['--region', '0.5,0.3,0.7'], 'is not X1,Y1,X2,Y2'),
        (['--center', '0.5,nan', '--zoom', '2'], 'finite numbers'),
        (['--zoom', '99', '--center', '0.5,0.5'], '99'),
        (['--max-size', '4'], '4'),
    ])
    def test_options_that_do_not_fit_are_usage_errors(self, args, says):
        result, output = _invoke(['cam1', 'snapshot', '--box', 'bench'] + args)
        assert result.exit_code == 2
        assert says in output
        self.post.assert_not_called()


VIDEO = {'width': 640, 'height': 480, 'fps': 30.0, 'frames': 150, 'camera_frames': 39,
         'stalled_s': 0.13, 'duration_s': 5.0, 'truncated': None, 'codec': 'mp4v'}


class TestRecord:
    def setup_method(self):
        self.mp4 = b'not-really-an-mp4'
        self.value = {'mp4_base64': base64.b64encode(self.mp4).decode(),
                      'bytes': len(self.mp4), 'video': dict(VIDEO)}
        self.post = mock.patch.object(
            webcam_mod, 'post_net_command',
            side_effect=lambda *a, **k: {'message': 'Recorded 5.0 s', 'value': self.value}).start()
        mock.patch.object(webcam_mod, '_get_box_ip_address', return_value='10.0.0.5').start()

    def teardown_method(self):
        mock.patch.stopall()

    def test_writes_the_decoded_video_to_out_and_describes_it(self, tmp_path):
        out = tmp_path / 'clip.mp4'
        result, output = _invoke(['cam1', 'record', '--box', 'bench', '--out', str(out)])
        assert result.exit_code == 0, output
        assert out.read_bytes() == self.mp4
        assert output.strip() == (f'Saved {out} ({len(self.mp4)} bytes, 640x480, '
                                  '5 s at 30 fps, 39 camera frames)')
        assert self.post.call_args.args[2:4] == ('cam1', 'record')
        # Five seconds unless told otherwise, and nothing the box is to choose.
        kwargs = self.post.call_args.kwargs
        assert kwargs['duration'] == 5.0 and not {'fps', 'max_size'} & set(kwargs)
        # The box answers when the recording is over.
        assert kwargs['http_timeout'] == 5.0 + webcam_mod.WEBCAM_RECORD_MARGIN

    def test_options_reach_the_box(self, tmp_path):
        _invoke(['cam1', 'record', '--box', 'bench', '--out', str(tmp_path / 'clip.mp4'),
                 '--duration', '20', '--fps', '12.5', '--max-size', '640'])
        kwargs = self.post.call_args.kwargs
        assert (kwargs['duration'], kwargs['fps'], kwargs['max_size']) == (20.0, 12.5, 640)
        assert kwargs['http_timeout'] == 20.0 + webcam_mod.WEBCAM_RECORD_MARGIN

    def test_default_filename_is_net_and_timestamp(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result, output = _invoke(['cam1', 'record', '--box', 'bench'])
        assert result.exit_code == 0, output
        files = list(tmp_path.glob('cam1-*.mp4'))
        assert len(files) == 1 and files[0].read_bytes() == self.mp4

    def test_json_output_carries_the_video(self, tmp_path, monkeypatch):
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        out = tmp_path / 'clip.mp4'
        result, output = _invoke(['cam1', 'record', '--box', 'bench', '--out', str(out)])
        assert result.exit_code == 0, output
        assert json.loads(output) == {'netname': 'cam1', 'path': str(out),
                                      'bytes': len(self.mp4), 'video': VIDEO}

    def test_a_recording_that_stopped_at_the_size_limit_is_saved_with_a_warning(self, tmp_path):
        self.value['video'].update(truncated='size', frames=70, duration_s=2.333)
        out = tmp_path / 'clip.mp4'
        result, output = _invoke(['cam1', 'record', '--box', 'bench', '--out', str(out),
                                  '--duration', '10'])
        assert result.exit_code == 0, output
        assert ('The recording stopped after 2.333 s of 10 s: the video reached the size '
                'limit. Record with a lower --fps or --max-size.') in output
        assert out.read_bytes() == self.mp4
        assert '2.333 s at 30 fps' in output

    def test_a_box_too_slow_to_keep_the_rate_is_a_warning(self, tmp_path):
        self.value['video'].update(truncated='slow', frames=100, duration_s=3.333)
        out = tmp_path / 'clip.mp4'
        result, output = _invoke(['cam1', 'record', '--box', 'bench', '--out', str(out)])
        assert result.exit_code == 0, output
        assert ('The box did not encode every frame in time: the video plays for 3.333 s '
                'of the 5 s, and too fast. Record with a lower --fps or --max-size.') in output
        assert 'size limit' not in output
        assert out.read_bytes() == self.mp4

    def test_a_camera_that_stopped_for_a_time_is_a_warning(self, tmp_path):
        self.value['video'].update(stalled_s=3.4)
        result, output = _invoke(['cam1', 'record', '--box', 'bench',
                                  '--out', str(tmp_path / 'clip.mp4')])
        assert result.exit_code == 0, output
        assert 'The camera delivered no new frame for 3.4 s of the recording.' in output
        assert 'lager webcam cam1 status --box bench' in output

    def test_a_recording_with_nothing_wrong_has_no_warning(self, tmp_path):
        # A camera in low light: a frame every second is not a camera that stopped.
        self.value['video'].update(stalled_s=1.0, camera_frames=5)
        result, output = _invoke(['cam1', 'record', '--box', 'bench',
                                  '--out', str(tmp_path / 'clip.mp4')])
        assert result.exit_code == 0, output
        assert len(output.strip().splitlines()) == 1

    @pytest.mark.parametrize('missing', ['mp4_base64', 'video'])
    def test_an_answer_without_the_video_or_what_describes_it_saves_nothing(
            self, tmp_path, missing):
        del self.value[missing]
        out = tmp_path / 'clip.mp4'
        result, output = _invoke(['cam1', 'record', '--box', 'bench', '--out', str(out)])
        assert result.exit_code == 1
        assert 'the box returned no video' in output
        assert not out.exists()

    def test_a_folder_that_does_not_exist_is_found_before_the_box_is_asked(self, tmp_path):
        out = tmp_path / 'missing' / 'clip.mp4'
        result, output = _invoke(['cam1', 'record', '--box', 'bench', '--out', str(out)])
        assert result.exit_code == 2
        assert f'The folder for --out does not exist: {tmp_path / "missing"}' in output
        self.post.assert_not_called()

    @pytest.mark.parametrize('option,value', [
        ('--duration', '0.1'), ('--duration', '61'), ('--duration', 'nan'),
        ('--fps', '0'), ('--fps', '120'), ('--max-size', '4'),
    ])
    def test_options_out_of_range_are_usage_errors(self, option, value):
        result, output = _invoke(['cam1', 'record', '--box', 'bench', option, value])
        assert result.exit_code == 2
        assert f"Invalid value for '{option}'" in output
        self.post.assert_not_called()

    def test_requires_net_name(self):
        mock.patch.object(webcam_mod, 'get_default_net', return_value=None).start()
        result, output = _invoke(['record', '--box', 'bench'])
        assert result.exit_code != 0
        assert 'NET_NAME required' in output


VIEW = {'zoom': 4.0, 'x': 0.59, 'y': 0.875, 'rotate': 0, 'flip_h': False, 'flip_v': False,
        'region': {'x1': 0.465, 'y1': 0.75, 'x2': 0.715, 'y2': 1.0},
        'width': 640, 'height': 480}


class TestView:
    def setup_method(self):
        self.value = dict(VIEW)
        self.post = mock.patch.object(
            webcam_mod, 'post_net_command',
            side_effect=lambda *a, **k: {'message': '', 'value': dict(self.value)}).start()
        mock.patch.object(webcam_mod, '_get_box_ip_address', return_value='10.0.0.5').start()

    def teardown_method(self):
        mock.patch.stopall()

    def _fields(self):
        kwargs = dict(self.post.call_args.kwargs)
        for name in ('role', 'quiet', 'http_timeout', 'box_ip', 'unknown_means_old_box'):
            kwargs.pop(name)
        return kwargs

    def test_no_options_reads_the_view(self):
        result, output = _invoke(['cam1', 'view', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert self.post.call_args.args[2:4] == ('cam1', 'view')
        assert self._fields() == {}
        assert 'cam1: zoom 4x, center 0.59,0.875, rotation 0' in output
        assert 'Showing: x 0.465 to 0.715, y 0.75 to 1 of the picture (640x480 pixels)' in output
        assert 'Clamped' not in output

    def test_zoom_and_center_go_in_one_request(self):
        self.value['clamped'] = ['y']
        result, output = _invoke(['cam1', 'view', '--box', 'bench',
                                  '--zoom', '4', '--center', '0.59,0.92'])
        assert result.exit_code == 0, output
        assert self.post.call_count == 1
        assert self._fields() == {'zoom': 4.0, 'x': 0.59, 'y': 0.92}
        assert 'Clamped to the nearest value that works: y' in output

    @pytest.mark.parametrize('args,fields', [
        (['--zoom-by', '0.5'], {'zoom_by': 0.5}),
        (['--pan', '-0.5,0'], {'dx': -0.5, 'dy': 0.0}),
        (['--region', '0.5,0.3,0.7,0.5'], {'region': [0.5, 0.3, 0.7, 0.5]}),
        (['--rotate', '90', '--flip-h', 'on'], {'rotate': 90, 'flip_h': True}),
        (['--flip-v', 'off'], {'flip_v': False}),
        (['--reset'], {'reset': True}),
    ])
    def test_each_option_is_the_field_the_box_takes(self, args, fields):
        result, output = _invoke(['cam1', 'view', '--box', 'bench'] + args)
        assert result.exit_code == 0, output
        assert self._fields() == fields

    def test_json_output_has_the_view_and_always_a_clamped_list(self, monkeypatch):
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        result, output = _invoke(['cam1', 'view', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert json.loads(output) == dict(VIEW, netname='cam1', clamped=[])

    @pytest.mark.parametrize('args', [
        ['--zoom', 'nan'], ['--zoom', 'abc'], ['--center', '0.5'], ['--rotate', '45'],
        ['--pan', 'left,0'], ['--zoom-by', '0'], ['--zoom-by', '-2'],
    ])
    def test_a_bad_value_is_a_usage_error_and_nothing_is_sent(self, args):
        result, _output = _invoke(['cam1', 'view', '--box', 'bench'] + args)
        assert result.exit_code == 2
        self.post.assert_not_called()

    @pytest.mark.parametrize('args,says', [
        (['--zoom', '2', '--zoom-by', '2'], 'Give --zoom or --zoom-by, not both.'),
        (['--center', '0.5,0.5', '--pan', '0.1,0'], 'Give --center or --pan, not both.'),
        (['--region', '0,0,0.5,0.5', '--zoom', '2', '--pan', '0.1,0'],
         'Do not give --zoom or --pan with it.'),
    ])
    def test_options_that_exclude_each_other_are_named_as_typed(self, args, says):
        result, output = _invoke(['cam1', 'view', '--box', 'bench'] + args)
        assert result.exit_code == 2
        assert says in output
        self.post.assert_not_called()

    @pytest.mark.parametrize('args,cls', [
        ([], 'read'),
        (['--zoom', '2'], 'actuate'),
        (['--reset'], 'actuate'),
        # Turning a flip off changes the picture as much as turning it on.
        (['--flip-h', 'off'], 'actuate'),
        (['--rotate', '0'], 'actuate'),
    ])
    def test_only_a_change_is_classed_as_actuating(self, args, cls):
        from cli.agent import safety
        params = webcam_mod.webcam_view.make_context('view', list(args)).params
        assert safety.classify_call('webcam view', params) == cls


STREAM = {'zoom': 4.0, 'x': 0.59, 'y': 0.41, 'rotate': 90, 'flip_h': True, 'flip_v': False,
          'region': {'x1': 0.465, 'y1': 0.285, 'x2': 0.715, 'y2': 0.535},
          'width': 480, 'height': 640, 'model': 'Doc Cam', 'fps': 29.8, 'frame_age': 0.02,
          'capturing': True,
          'mode': {'width': 640, 'height': 480, 'fps': 30}, 'mode_error': None,
          'modes': [{'width': 640, 'height': 480, 'fps': [30]},
                    {'width': 3264, 'height': 2448, 'fps': [30, 15]}],
          'full_res': {'width': 3264, 'height': 2448, 'fps': 15}}


class TestStatus:
    def setup_method(self):
        self.value = {'running': True, 'url': 'http://10.0.0.5:8086/', 'port': 8086,
                      'video_device': '/dev/video0', 'source': 'cli', 'started_by': 'alice',
                      'stream': dict(STREAM)}
        self.post = mock.patch.object(
            webcam_mod, 'post_net_command',
            side_effect=lambda *a, **k: {'message': '', 'value': self.value}).start()
        mock.patch.object(webcam_mod, '_get_box_ip_address', return_value='10.0.0.5').start()

    def teardown_method(self):
        mock.patch.stopall()

    def test_a_running_stream_is_described(self):
        result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert self.post.call_args.args[2:4] == ('cam1', 'status')
        assert self.post.call_args.kwargs['detail'] is True
        assert _lines(output) == [
            'cam1: streaming on port 8086 (/dev/video0), started via cli by alice',
            '  Camera: Doc Cam, 640x480 at 30 fps',
            '  Frames: 29.8 fps measured, newest 0.02 s old',
            '  View: zoom 4x, center 0.59,0.41, rotation 90, flipped left to right',
            '  Showing: x 0.465 to 0.715, y 0.285 to 0.535 of the picture',
            '  Full resolution: 3264x2448 (snapshot --full-res)',
        ]

    def test_json_output(self, monkeypatch):
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert json.loads(output) == {
            'netname': 'cam1', 'running': True, 'url': 'http://10.0.0.5:8086/', 'port': 8086,
            'video_device': '/dev/video0', 'source': 'cli', 'started_by': 'alice',
            'stream': STREAM}

    def test_no_stream_says_how_to_start_one(self, monkeypatch):
        self.value = {'running': False}
        result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert 'cam1: this net has no stream.' in output
        assert 'lager webcam cam1 start --box bench' in output
        monkeypatch.setenv('LAGER_OUTPUT', 'json')
        result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert json.loads(output) == {'netname': 'cam1', 'running': False}

    @pytest.mark.parametrize('stream', [None, {}, {'zoom': None, 'fps': 30.0}])
    def test_a_stream_that_does_not_report_its_view_still_answers(self, stream):
        # A box, or a stream started by one, from before the view was reported.
        self.value['stream'] = stream
        result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert result.exit_code == 0, output
        assert 'streaming on port 8086' in output
        assert 'does not report its view' in output

    def test_no_larger_mode_means_no_full_resolution_line(self):
        self.value['stream']['full_res'] = None
        _result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert 'Full resolution' not in output

    def test_a_new_stream_has_no_frames_because_nobody_asked_for_one(self):
        # The camera opens for the first snapshot or viewer. Until then
        # there is no frame, and that is not a fault to report.
        self.value['stream'].update(frame_age=None, fps=0.0, capturing=False)
        _result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert ('  Frames: none yet. The camera opens for the first snapshot or viewer'
                in output)

    def test_a_camera_that_stopped_is_not_shown_at_its_old_rate(self):
        # Frames came, then the camera went away and the stream let it go.
        self.value['stream'].update(frame_age=42.5, fps=0.0, capturing=False)
        _result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert ('  Frames: none for 42.5 s. The camera stopped delivering; the next '
                'snapshot or viewer looks for it again') in output

    def test_a_mac_stream_without_camera_access_says_where_to_allow_it(self):
        self.value['stream'].update(frame_age=None, fps=0.0, capturing=False, camera_access='denied')
        _result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert ('  Camera access: denied. macOS has not let the stream use the camera: allow it '
                'under System Settings > Privacy & Security > Camera') in output

    def test_granted_or_linux_access_is_not_mentioned(self):
        for access in ('granted', None):
            self.value['stream']['camera_access'] = access
            _result, output = _invoke(['cam1', 'status', '--box', 'bench'])
            assert 'Camera access' not in output

    def test_an_open_camera_that_delivers_nothing_is_told_apart(self):
        self.value['stream'].update(frame_age=None, fps=0.0, capturing=True)
        _result, output = _invoke(['cam1', 'status', '--box', 'bench'])
        assert '  Frames: none. The camera is open and delivers no frames' in output


def _box_webcam_controls():
    """The box's webcam helper module, loaded from its file: the CLI cannot
    import box code, so the limits it checks are copies."""
    import importlib.util
    from pathlib import Path
    path = (Path(__file__).resolve().parents[3] / 'box' / 'lager' / 'automation'
            / 'webcam' / 'controls.py')
    spec = importlib.util.spec_from_file_location('box_webcam_controls', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _option(command, name):
    return next(p for p in command.params if p.name == name)


class TestLimitsAndTheBoxAgree:
    def test_snapshot_limits_are_the_boxs(self):
        box = _box_webcam_controls()
        zoom = _option(webcam_mod.webcam_snapshot, 'zoom').type
        assert (zoom.min, zoom.max) == (box.ZOOM_MIN, box.STILL_ZOOM_MAX)
        assert _option(webcam_mod.webcam_snapshot, 'max_size').type.min == box.MAX_SIZE_MIN

    def test_record_limits_are_the_boxs(self):
        box = _box_webcam_controls()
        duration = _option(webcam_mod.webcam_record, 'duration').type
        assert (duration.min, duration.max) == (box.RECORD_MIN_S, box.RECORD_MAX_S)
        fps = _option(webcam_mod.webcam_record, 'fps').type
        assert (fps.min, fps.max) == (box.RECORD_FPS_MIN, box.RECORD_FPS_MAX)
        assert _option(webcam_mod.webcam_record, 'max_size').type.min == box.MAX_SIZE_MIN

    def test_record_defaults_in_the_help_are_the_boxs(self):
        box = _box_webcam_controls()
        assert f'(default: {box.RECORD_SIZE_DEFAULT})' in _option(
            webcam_mod.webcam_record, 'max_size').help
        assert f'{box.RECORD_FPS_DEFAULT_MAX:g} at most' in _option(
            webcam_mod.webcam_record, 'fps').help

    def test_the_cli_waits_longer_for_a_recording_than_the_box_does(self):
        # Otherwise the CLI gives up on a recording that the box still sends.
        assert webcam_mod.WEBCAM_RECORD_MARGIN > _box_webcam_controls().RECORD_WAIT_S

    def test_every_view_option_is_one_the_box_takes(self):
        box = _box_webcam_controls()
        sent = {'zoom', 'zoom_by', 'x', 'y', 'dx', 'dy', 'region', 'rotate', 'flip_h',
                'flip_v', 'reset'}
        assert sent == set(box.VIEW_FIELDS)

    def test_every_view_option_counts_as_a_change(self):
        # An option left out of this list would be classed as a read, and
        # run under LAGER_READ_ONLY and without the box lock.
        from cli.agent import safety
        options = {p.name for p in webcam_mod.webcam_view.params} - {'box'}
        assert set(safety.READS_WITHOUT['webcam view']) == options


class TestUnknownCommand:
    def test_the_unknown_word_is_named_not_the_net(self):
        result, output = _invoke(['cam1', 'zoom', '4', '--box', 'bench'])
        assert result.exit_code == 2
        assert "No such command 'zoom'" in output
        assert 'snapshot, start, status, stop, view' in output
        assert "'cam1'" not in output


class TestAnOlderBox:
    """A box from before a webcam command answers that it does not know it."""

    def _run(self, args, error):
        resp = mock.MagicMock(status_code=400)
        resp.json.return_value = {'success': False, 'error': error}
        with mock.patch('requests.post', return_value=resp), \
                mock.patch('cli.gateway_auth.auth_headers_for_box', return_value={}), \
                mock.patch('cli.box_storage._check_gateway', side_effect=lambda r, ip: r), \
                mock.patch.object(webcam_mod, '_get_box_ip_address', return_value='10.0.0.5'):
            return _invoke(args)

    def test_it_is_not_supported_with_the_update_to_run(self):
        result, output = self._run(['cam1', 'view', '--zoom', '2', '--box', 'bench'],
                                   "Unknown action 'view' for webcam")
        assert result.exit_code == exit_codes.NOT_SUPPORTED
        assert "this box does not have the 'view' command for this net" in output
        assert 'lager update --box 10.0.0.5' in output

    def test_a_box_from_before_recording_says_so(self, tmp_path):
        out = tmp_path / 'clip.mp4'
        result, output = self._run(['cam1', 'record', '--box', 'bench', '--out', str(out)],
                                   "Unknown action 'record' for webcam")
        assert result.exit_code == exit_codes.NOT_SUPPORTED
        assert "this box does not have the 'record' command for this net" in output
        assert not out.exists()

    def test_any_other_refusal_is_still_a_usage_error(self):
        result, output = self._run(['cam1', 'view', '--zoom', '2', '--box', 'bench'],
                                   'zoom must be a number')
        assert result.exit_code == exit_codes.USAGE
        assert 'zoom must be a number' in output
        assert 'lager update' not in output


def test_an_unknown_action_is_a_usage_error_unless_the_caller_chose_the_name():
    # `lager custom NET ACTION` sends what the user typed: an action the
    # driver lacks is their mistake, not an old box.
    import click
    from cli.core import net_helpers

    resp = mock.MagicMock(status_code=400)
    resp.json.return_value = {'success': False, 'error': "Unknown action 'blink' for led"}

    @click.command()
    @click.pass_context
    def cmd(ctx):
        net_helpers.post_net_command(ctx, '192.0.2.4', 'led1', 'blink')

    with mock.patch('requests.post', return_value=resp), \
            mock.patch('cli.gateway_auth.auth_headers_for_box', return_value={}), \
            mock.patch('cli.box_storage._check_gateway', side_effect=lambda r, ip: r):
        result = CliRunner().invoke(cmd, [])
    assert result.exit_code == exit_codes.USAGE
    assert "Unknown action 'blink' for led" in result.output
